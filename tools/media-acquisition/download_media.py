#!/usr/bin/env python
"""Stage 4a - Acquire the selected source media with yt-dlp.

Authorization: the user explicitly authorised downloading the 20 selected Shorts on
2026-12-02 (recorded in config/channel-config.json and PROJECT_MAP.md). This tool performs no
DRM bypass, no geo bypass and no login bypass; it downloads the public renditions the site
serves to an anonymous client, exactly as a browser would.

Behaviour
---------
* sequential, one download at a time (no parallel network or disk contention);
* resumable: an existing complete file is skipped; yt-dlp continues partial files;
* each finished file is probed with ffprobe and hashed, and a per-video record is written;
* the log is append-only so an interrupted run leaves a truthful trail.

Writes:
  research/original-media/<video_id>.<ext>
  research/metadata/media-acquisition.jsonl
  logs/stage4-download.log
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SETTINGS = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
CHANNEL = json.loads((PROJECT_ROOT / "config" / "channel-config.json").read_text(encoding="utf-8"))
MEDIA = PROJECT_ROOT / "research" / "original-media"
META = PROJECT_ROOT / "research" / "metadata"
LOGS = PROJECT_ROOT / "logs"
YTDLP = SETTINGS["binaries"]["ytdlp"]
FFPROBE = SETTINGS["binaries"]["ffprobe"]

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for block in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def probe(path: Path) -> dict:
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
         str(path)],
        capture_output=True, text=True, encoding="utf-8", timeout=300,
    )
    if r.returncode != 0:
        return {"status": "probe_failed", "error": r.stderr[-400:]}
    raw = json.loads(r.stdout or "{}")
    streams = raw.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), {})
    fps = None
    for key in ("avg_frame_rate", "r_frame_rate"):
        val = v.get(key)
        if val and "/" in str(val):
            num, den = str(val).split("/")
            try:
                if float(den) != 0:
                    fps = round(float(num) / float(den), 4)
            except ValueError:
                pass
        if fps:
            break
    return {
        "status": "ok",
        "container": raw.get("format", {}).get("format_name"),
        "duration_s": float(raw.get("format", {}).get("duration") or 0) or None,
        "video": {
            "codec": v.get("codec_name"),
            "width": v.get("width"),
            "height": v.get("height"),
            "fps": fps,
            "nb_frames": v.get("nb_frames"),
            "pix_fmt": v.get("pix_fmt"),
        },
        "audio": {
            "codec": a.get("codec_name"),
            "sample_rate": a.get("sample_rate"),
            "channels": a.get("channels"),
        } if a else None,
    }


def existing(vid: str) -> Path | None:
    for ext in VIDEO_EXTS:
        p = MEDIA / f"{vid}{ext}"
        if p.exists() and p.stat().st_size > 1024:
            return p
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage 4a media acquisition")
    ap.add_argument("--only", nargs="*", help="restrict to these video ids")
    ap.add_argument("--force", action="store_true", help="re-download even if a file exists")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    auth = (CHANNEL.get("access") or {})
    if not auth.get("media_permitted"):
        print("media download is NOT authorized in config/channel-config.json; refusing to run")
        sys.exit(3)

    sel_path = PROJECT_ROOT / "research" / "selected-videos" / "analysis-selection.json"
    if not sel_path.exists():
        sel_path = PROJECT_ROOT / "research" / "selected-videos" / "top20-ranking.json"
    ranking = json.loads(sel_path.read_text(encoding="utf-8"))
    entries = ranking["ranking"]
    if args.only:
        want = set(args.only)
        entries = [e for e in entries if e["video_id"] in want]
    if args.limit:
        entries = entries[: args.limit]

    MEDIA.mkdir(parents=True, exist_ok=True)
    META.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    rec_path = META / "media-acquisition.jsonl"
    log_path = LOGS / "stage4-download.log"

    done_ids = set()
    if rec_path.exists():
        for line in rec_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    rec = json.loads(line)
                    if rec.get("status") == "complete":
                        done_ids.add(rec["video_id"])
                except (json.JSONDecodeError, KeyError):
                    continue

    print(f"[dl] {len(entries)} selected, {len(done_ids)} already downloaded")
    t0 = time.time()
    consecutive_failures = 0
    MAX_CONSECUTIVE_FAILURES = 3
    for i, e in enumerate(entries, 1):
        vid = e["video_id"]
        target = existing(vid)
        if target and vid in done_ids and not args.force:
            print(f"[dl] {i}/{len(entries)} {vid} already complete, skipping")
            continue
        if target and vid not in done_ids:
            # file present but no complete record: verify it rather than re-downloading
            info = probe(target)
            if info.get("status") == "ok" and (info.get("duration_s") or 0) > 0.5:
                rec = {
                    "video_id": vid,
                    "status": "complete",
                    "acquired_at_utc": now_utc(),
                    "method": "yt-dlp (previous run, verified on disk)",
                    "file": str(target.relative_to(PROJECT_ROOT)).replace("\\", "/"),
                    "bytes": target.stat().st_size,
                    "sha256": sha256_file(target),
                    "probe": info,
                }
                with rec_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec) + "\n")
                done_ids.add(vid)
                print(f"[dl] {i}/{len(entries)} {vid} verified existing file")
                continue

        url = e.get("url") or f"https://www.youtube.com/watch?v={vid}"
        out_tmpl = str(MEDIA / f"{vid}.%(ext)s")
        cmd = [
            YTDLP,
            "--no-playlist",
            "--no-progress",
            "--newline",
            "--continue",
            "--retries", "5",
            "--fragment-retries", "10",
            "--socket-timeout", "30",
            "--sleep-interval", "2",
            "--max-sleep-interval", "5",
            "--merge-output-format", "mp4",
            "-f", "bv*+ba/b",
            "--write-info-json",
            "--no-write-thumbnail",
            "-o", out_tmpl,
            "--print", "after_move:filepath",
            url,
        ]
        print(f"[dl] {i}/{len(entries)} {vid} downloading ...")
        with log_path.open("a", encoding="utf-8", errors="replace") as lf:
            lf.write(f"\n=== {now_utc()} {vid} {' '.join(cmd)}\n")
            lf.flush()
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, encoding="utf-8", errors="replace",
                                  timeout=3600)
            lf.write(proc.stdout or "")
            lf.write(f"\n=== rc={proc.returncode} at {now_utc()}\n")
        printed = [l.strip() for l in (proc.stdout or "").splitlines() if l.strip()]
        path_line = printed[-1] if printed else ""
        target = existing(vid)
        if proc.returncode != 0 or target is None:
            rec = {
                "video_id": vid,
                "status": "failed",
                "at_utc": now_utc(),
                "returncode": proc.returncode,
                "log_tail": (proc.stdout or "")[-1500:],
                "cmd": cmd,
            }
            with rec_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
            consecutive_failures += 1
            print(f"[dl] {i}/{len(entries)} {vid} FAILED "
                  f"({consecutive_failures}/{MAX_CONSECUTIVE_FAILURES} consecutive) "
                  f"see logs/stage4-download.log")
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                print(f"[dl] ABORT: {consecutive_failures} downloads failed in a row. "
                      f"Progress is saved; fix the cause and re-run to resume.")
                sys.exit(2)
            continue

        info = probe(target)
        rec = {
            "video_id": vid,
            "status": "complete" if info.get("status") == "ok" else "probe_failed",
            "acquired_at_utc": now_utc(),
            "method": "yt-dlp, best available video+audio, no DRM/geo/login bypass",
            "authorization": "user authorised 2026-12-02",
            "file": str(target.relative_to(PROJECT_ROOT)).replace("\\", "/"),
            "bytes": target.stat().st_size,
            "sha256": sha256_file(target),
            "ytdlp_reported_path": path_line,
            "probe": info,
        }
        with rec_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        if rec["status"] == "complete":
            done_ids.add(vid)
            consecutive_failures = 0
            v = info.get("video", {})
            print(f"[dl] {i}/{len(entries)} {vid} ok "
                  f"{v.get('width')}x{v.get('height')} {v.get('fps')}fps "
                  f"{info.get('duration_s')}s {rec['bytes']/1e6:.1f}MB")

    elapsed = time.time() - t0
    print(f"[dl] finished in {elapsed/60:.1f} min, {len(done_ids)} verified files")

    # flag videos whose probed properties disagree with the ranking metadata
    mismatches = []
    if rec_path.exists():
        for line in rec_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("status") != "complete":
                continue
            e = next((x for x in entries if x["video_id"] == rec["video_id"]), None)
            if not e:
                continue
            pr = rec.get("probe") or {}
            v = pr.get("video") or {}
            if e.get("duration_seconds") and pr.get("duration_s"):
                if abs(pr["duration_s"] - e["duration_seconds"]) > 1.5:
                    mismatches.append((rec["video_id"], "duration",
                                       e["duration_seconds"], pr["duration_s"]))
            res = f"{v.get('width')}x{v.get('height')}"
            if e.get("source_resolution") and res != e["source_resolution"]:
                mismatches.append((rec["video_id"], "resolution", e["source_resolution"], res))
    if mismatches:
        print("[dl] metadata vs file mismatches (recorded, not corrected):")
        for m in mismatches:
            print("   ", m)


if __name__ == "__main__":
    main()
