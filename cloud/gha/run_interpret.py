#!/usr/bin/env python3
"""GitHub Actions driver for the AI frame-interpretation stage.

Why this exists
---------------
The laptop has to be off, so a GitHub-hosted Ubuntu runner does the network
work. That runner has about 14 GB of disk, which cannot hold the 49 GB PNG
archive. The driver therefore extracts one video at a time at the width the
interpreter already sends (720 px) as JPEG, interprets the frames that are
still missing, then deletes the frames. The canonical manifests and the
interpretations are committed by the workflow, so every run resumes exactly
where the previous one stopped.

Media is downloaded from the `media-v1` release by the workflow before this
script runs; it is not fetched here.

Quota
-----
The Gemini free tier allows 500 requests per *project* per Pacific day. The
interpreter already turns a daily 429 into a `QUOTA_EXHAUSTED.json` marker and
exits; this driver stops on that exit code and leaves the rest for the next
scheduled run. Do not run the laptop pipeline at the same time.

Exit codes come from `interpret_frames.py` (0 ok, 2 aborted, 3 quota paused,
6 runtime limit). The driver treats a daily quota stop and a runtime-limit stop
as planned ends of the window (exit 0) so the Actions page only goes red for a
real problem; an outage abort (2) stays red. Any stop ends the video loop.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
R = ROOT / "research"
MEDIA = R / "original-media"
FRAMES = R / "extracted-frames"
INTERP = R / "frame-interpretations"
CACHE = R / "ai-input-cache"
PY = sys.executable

# The interpreter downscales to this width before sending, so extracting at the
# same width loses nothing the model would see and keeps the runner under 14 GB.
SCALE_W = 720
MEDIA_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}


def free_gb() -> float:
    return shutil.disk_usage(ROOT).free / 1e9


def video_order() -> list[str]:
    p = R / "selected-videos" / "analysis-selection.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    return [entry["video_id"] for entry in doc.get("ranking", [])]


def manifest_len(vid: str) -> int:
    p = FRAMES / vid / "frames.manifest.jsonl"
    if not p.exists():
        raise SystemExit(f"[gha] missing manifest: {p}")
    return sum(1 for line in p.read_text(encoding="utf-8").splitlines() if line.strip())


def done_count(vid: str) -> int:
    p = INTERP / f"{vid}.interpretations.jsonl"
    if not p.exists():
        return 0
    ids: set[str] = set()
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            ids.add(json.loads(line)["frame_id"])
        except (json.JSONDecodeError, KeyError):
            continue
    return len(ids)


def find_media(vid: str) -> Path:
    for p in MEDIA.glob(f"{vid}.*"):
        if p.suffix.lower() in MEDIA_EXTS:
            return p
    raise SystemExit(f"[gha] media for {vid} not found in {MEDIA}")


def commit_progress(vid: str) -> bool:
    """Commit what this video wrote, so a killed job never loses hours of work.

    The workflow's final commit step is still the backstop, but it only runs if
    the job is allowed to finish. A runner that dies, or a job cancelled at the
    6-hour cap, would otherwise throw away every interpretation written since
    the previous push. The phone-readable `reports/cloud-status.json` is
    refreshed in the same commit, so the progress file is never one run stale.
    Returns True when a commit was pushed.
    """
    def run(*cmd: str) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)

    status_py = ROOT / "cloud" / "gha" / "write_status.py"
    if status_py.exists():
        subprocess.run([sys.executable, str(status_py), "--root", str(ROOT)],
                       cwd=ROOT, capture_output=True, text=True)
    status_json = ROOT / "reports" / "cloud-status.json"
    paths = ["research/frame-interpretations"]
    if status_json.exists():
        paths.append("reports/cloud-status.json")
    if run("git", "add", "-A", *paths).returncode != 0:
        print("[gha] warning: could not stage interpretations", flush=True)
        return False
    if run("git", "diff", "--cached", "--quiet").returncode == 0:
        return False

    summary = ""
    try:
        doc = json.loads(status_json.read_text(encoding="utf-8"))
        summary = f"{doc['done']}/{doc['total']} ({doc['percent']}%) "
    except (OSError, ValueError, KeyError):
        pass

    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if run("git", "commit", "-m",
           f"interpret: {summary}{vid} progress {stamp}").returncode != 0:
        print("[gha] warning: could not commit interpretations", flush=True)
        return False
    pull = run("git", "pull", "--rebase", "--autostash", "origin", "main")
    if pull.returncode != 0:
        # Leave the working tree usable for the final commit step.
        run("git", "rebase", "--abort")
        print(f"[gha] warning: could not rebase before push: {pull.stderr[-300:]}", flush=True)
        return False
    push = run("git", "push", "origin", "HEAD:main")
    if push.returncode != 0:
        print(f"[gha] warning: push failed, final step will retry: {push.stderr[-300:]}",
              flush=True)
        return False
    print(f"[gha] committed progress for {vid}", flush=True)
    return True


def extract(vid: str, expected: int) -> None:
    fdir = FRAMES / vid / "frames"
    if fdir.exists():
        shutil.rmtree(fdir)
    fdir.mkdir(parents=True)

    media = find_media(vid)
    # A 720x1280 JPEG is ~0.13 MB; the margin covers the repo, media and Python.
    need_gb = expected * 0.3e-3 + 1.0
    if free_gb() < need_gb:
        raise SystemExit(f"[gha] not enough disk for {vid}: need ~{need_gb:.1f} GB, "
                         f"have {free_gb():.1f} GB")

    cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error",
        "-i", str(media),
        "-map", "0:v:0",
        "-fps_mode", "passthrough",
        # The model receives 720 px JPEG, so encode that once here. PNG at this
        # width is ~6x larger and ~2.5x slower, and would only be re-encoded.
        "-vf", f"scale={SCALE_W}:-2:flags=area",
        "-q:v", "2",
        str(fdir / f"{vid}_S%06d.jpg"),
    ]
    t0 = time.time()
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"[gha] ffmpeg failed for {vid} rc={proc.returncode}: "
                         f"{proc.stderr[-1500:]}")
    n = sum(1 for _ in fdir.glob("*.jpg"))
    print(f"[gha] {vid}: extracted {n} frames in {time.time() - t0:.0f}s "
          f"({free_gb():.1f} GB free)", flush=True)
    if n != expected:
        shutil.rmtree(fdir, ignore_errors=True)
        raise SystemExit(f"[gha] frame-count mismatch for {vid}: extracted {n}, "
                         f"manifest says {expected}; refusing to interpret misaligned frames")


def main() -> int:
    ap = argparse.ArgumentParser(description="GitHub Actions AI interpretation driver")
    ap.add_argument("--max-runtime-minutes", type=int, default=300,
                    help="stop starting new videos after this many minutes")
    ap.add_argument("--only", nargs="*", help="restrict to these video IDs")
    args = ap.parse_args()

    deadline = time.time() + args.max_runtime_minutes * 60
    if shutil.which("ffmpeg") is None:
        raise SystemExit("[gha] ffmpeg is not on PATH; the workflow must install it")
    order = video_order()
    if args.only:
        order = [v for v in order if v in set(args.only)]
    print(f"[gha] {len(order)} videos, deadline in {args.max_runtime_minutes} min, "
          f"{free_gb():.1f} GB free", flush=True)

    processed = 0
    for vid in order:
        if time.time() >= deadline:
            print("[gha] deadline reached before starting the next video", flush=True)
            break

        expected = manifest_len(vid)
        done = done_count(vid)
        if done >= expected:
            print(f"[gha] {vid}: complete ({done}/{expected})", flush=True)
            continue

        print(f"[gha] {vid}: {done}/{expected} done, {expected - done} to interpret",
              flush=True)
        extract(vid, expected)
        try:
            remaining = max(1, int((deadline - time.time()) / 60))
            cmd = [PY, str(ROOT / "tools" / "ai-frame-analysis" / "interpret_frames.py"),
                   "--video", vid, "--workers", "2",
                   "--max-runtime-minutes", str(remaining)]
            rc = subprocess.run(cmd).returncode
        finally:
            shutil.rmtree(FRAMES / vid / "frames", ignore_errors=True)
            shutil.rmtree(CACHE / vid, ignore_errors=True)

        processed += 1
        commit_progress(vid)
        if rc == 0:
            continue
        if rc == 3:
            # A daily 429 is the expected end of a quota window, not a failure:
            # exit green so the Actions page only goes red for real problems.
            print("[gha] daily quota exhausted; stopping cleanly (next window resumes)",
                  flush=True)
            return 0
        if rc == 2:
            print("[gha] interpreter aborted after a provider outage; stopping", flush=True)
            return 2
        if rc == 6:
            print("[gha] runtime limit reached; stopping cleanly (next run resumes)", flush=True)
            return 0
        print(f"[gha] interpreter exited rc={rc}; stopping", flush=True)
        return 1

    print(f"[gha] done: {processed} video(s) processed this run", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
