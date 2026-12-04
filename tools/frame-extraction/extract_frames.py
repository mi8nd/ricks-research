#!/usr/bin/env python
"""Stage 4b - Lossless frame extraction + canonical 30 FPS timeline.

Produces, per video:
  research/extracted-frames/<id>/frames/<id>_S000000.png ...   every source frame
  research/extracted-frames/<id>/frames.manifest.jsonl         one record per source frame
  research/extracted-frames/<id>/canonical-timeline.jsonl      one record per 1/30 s slot
  research/extracted-frames/<id>/extraction-report.json        coverage + integrity

Design notes (why this shape):
  * A SINGLE ffmpeg decode produces both the PNGs and the exact presentation timestamps,
    via the `showinfo` filter parsed from stderr. File N therefore provably corresponds to
    showinfo entry N - no reliance on two independent tools agreeing.
  * `-fps_mode passthrough` (a.k.a. -vsync 0) stops ffmpeg duplicating or dropping frames,
    so the native frame count is preserved exactly.
  * Canonical positions are *references* to source frames. A repeated position is recorded
    as `sample_kind="duplicated"` and is NOT written as a second PNG file: the brief allows
    referencing the same source frame, and it forbids inventing new observations.
  * Resumable: a video whose report already exists with status "complete" is skipped.
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SETTINGS = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
MEDIA = PROJECT_ROOT / "research" / "original-media"
FRAMES_ROOT = PROJECT_ROOT / "research" / "extracted-frames"
FFMPEG = SETTINGS["binaries"]["ffmpeg"]
FFPROBE = SETTINGS["binaries"]["ffprobe"]
FPS = SETTINGS["canonical_timeline"]["fps"]
DT = 1.0 / FPS

SHOWINFO_RE = re.compile(
    r"\[(?:Parsed_)?showinfo[^\]]*\]\s*"
    r"n:\s*(?P<n>\d+)\s+pts:\s*(?P<pts>-?\d+)\s+"
    r"pts_time:\s*(?P<pts_time>-?[0-9.]+)"
)


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path, chunk: int = 8 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def probe_video(path: Path) -> dict:
    proc = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, encoding="utf-8", timeout=300,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr[-1500:])
    return json.loads(proc.stdout)


def extract(path: Path, outdir: Path, logdir: Path) -> dict:
    frames_dir = outdir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)

    # remove any partial frames from an interrupted attempt
    for p in frames_dir.glob("*.png"):
        p.unlink()

    cmd = [
        FFMPEG, "-hide_banner", "-nostdin", "-v", "info",
        "-i", str(path),
        "-map", "0:v:0",
        "-fps_mode", "passthrough",
        "-vf", "showinfo",
        "-pix_fmt", "rgb24",
        "-compression_level", "6",
        str(frames_dir / f"{path.stem}_S%06d.png"),
    ]
    log_path = logdir / f"{path.stem}.ffmpeg-extract.log"
    t0 = time.time()
    with log_path.open("w", encoding="utf-8", errors="replace") as logfh:
        proc = subprocess.run(cmd, capture_output=False, stdout=logfh, stderr=logfh,
                              text=True, timeout=7200)
    elapsed = time.time() - t0
    log_text = log_path.read_text(encoding="utf-8", errors="replace")

    ts = []
    for m in SHOWINFO_RE.finditer(log_text):
        ts.append({
            "n": int(m.group("n")),
            "pts": int(m.group("pts")),
            "pts_time": float(m.group("pts_time")),
        })
    ts.sort(key=lambda r: r["n"])

    files = sorted(frames_dir.glob("*.png"))
    return {
        "ffmpeg_returncode": proc.returncode,
        "decode_seconds": round(elapsed, 2),
        "timestamps": ts,
        "files": files,
        "log_path": str(log_path.relative_to(PROJECT_ROOT)),
    }


def build_canonical(pts_times: list[float], duration_s: float | None) -> list[dict]:
    """Map every 30 fps canonical slot to the source frame that is on screen during it.

    Convention: a slot [t, t+DT) shows the last source frame whose pts_time <= t. This is
    the display convention for video, not interpolation - no new pixel content is invented.

    `sample_kind` values:
      exact                  canonical time coincides with a source frame pts_time
      nearest_source_frame   canonical time falls inside a source frame's display span;
                             this source frame is referenced for the first time
      reused_source_frame    same source frame as an earlier canonical slot (source fps
                             lower than 30, or a duplicate-fps stream)
      held_last_frame        canonical time is past the last source frame; the final frame
                             is held (a real property of the file, measured, not invented)
      before_first_source_frame  canonical time precedes the first frame (negative start)

    `duplicate_of` is the canonical index where this source frame first appeared, or null.
    """
    if not pts_times:
        return []
    start = pts_times[0]
    span_end = pts_times[-1]
    deltas = [pts_times[i + 1] - pts_times[i] for i in range(len(pts_times) - 1)]
    last_dt = statistics.median(deltas) if deltas else DT

    end_of_media = span_end + max(last_dt, 1e-6)
    if duration_s and duration_s > 0:
        # Prefer the container duration, but never let audio padding add more than one slot
        # beyond the real end of the video stream.
        end_of_media = min(max(end_of_media, duration_s), end_of_media + DT)
    n_slots = max(1, int(math.ceil((end_of_media - start) / DT - 1e-9)))

    first_index_of_source: dict[int, int] = {}
    out = []
    for n in range(n_slots):
        t = start + n * DT
        # last source frame whose pts_time <= t
        i = bisect.bisect_right(pts_times, t + 1e-9) - 1
        if i < 0:
            i = 0
            kind = "before_first_source_frame"
        elif i >= len(pts_times) - 1 and t > pts_times[-1] + 1e-9:
            i = len(pts_times) - 1
            kind = "held_last_frame"
        elif abs(pts_times[i] - t) < 1e-6:
            kind = "exact"
        else:
            kind = "nearest_source_frame"

        first_n = first_index_of_source.get(i)
        if first_n is not None and first_n != n:
            kind = "reused_source_frame"
        first_index_of_source.setdefault(i, n)

        out.append({
            "canonical_index": n,
            "time_seconds": round(t, 6),
            "source_frame_index": i,
            "source_pts_time": pts_times[i],
            "sample_kind": kind,
            "duplicate_of": first_index_of_source[i] if kind == "reused_source_frame" else None,
            "source_delta_s": round(t - pts_times[i], 6),
        })
    return out


def process_video(path: Path, force: bool) -> dict:
    vid = path.stem
    outdir = FRAMES_ROOT / vid
    logdir = PROJECT_ROOT / "logs" / "frame-extraction"
    logdir.mkdir(parents=True, exist_ok=True)
    report_path = outdir / "extraction-report.json"

    if report_path.exists() and not force:
        existing = json.loads(report_path.read_text(encoding="utf-8"))
        if existing.get("status") == "complete":
            print(f"[extract] {vid}: already complete, skipping")
            return existing

    outdir.mkdir(parents=True, exist_ok=True)
    probe = probe_video(path)
    vstream = next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), {})
    duration = None
    try:
        duration = float(probe["format"]["duration"])
    except Exception:
        try:
            duration = float(vstream.get("duration"))
        except Exception:
            duration = None

    print(f"[extract] {vid}: decoding all frames ...")
    res = extract(path, outdir, logdir)
    ts = res["timestamps"]
    files = res["files"]

    problems = []
    if res["ffmpeg_returncode"] != 0:
        problems.append(f"ffmpeg rc={res['ffmpeg_returncode']}")
    if len(files) != len(ts):
        problems.append(f"file/timestamp mismatch: {len(files)} files vs {len(ts)} timestamps")

    # numeric ordering check on filenames
    expected_names = [f"{vid}_S{i+1:06d}.png" for i in range(len(files))]
    actual_names = [f.name for f in files]
    if actual_names != expected_names:
        problems.append("frame filenames are not a contiguous numbered sequence")

    pts_times = [r["pts_time"] for r in ts]

    manifest_path = outdir / "frames.manifest.jsonl"
    tmp_manifest = manifest_path.with_suffix(".jsonl.tmp")
    total_bytes = 0
    with tmp_manifest.open("w", encoding="utf-8") as fh:
        for idx, f in enumerate(files):
            size = f.stat().st_size
            total_bytes += size
            rec = {
                "source_frame_id": f"{vid}_S{idx:06d}",
                "source_frame_index": idx,
                "file": f"frames/{f.name}",
                "sha256": sha256_file(f),
                "bytes": size,
                "width": vstream.get("width"),
                "height": vstream.get("height"),
                "pix_fmt": "rgb24",
                "pts": ts[idx]["pts"] if idx < len(ts) else None,
                "pts_time": ts[idx]["pts_time"] if idx < len(ts) else None,
                "pts_showinfo_n": ts[idx]["n"] if idx < len(ts) else None,
                "canonical_usage": "unused",
            }
            fh.write(json.dumps(rec) + "\n")
    tmp_manifest.replace(manifest_path)

    # canonical timeline
    canonical = build_canonical(pts_times, duration)
    canonical_path = outdir / "canonical-timeline.jsonl"
    tmp_canon = canonical_path.with_suffix(".jsonl.tmp")
    used = set()
    with tmp_canon.open("w", encoding="utf-8") as fh:
        for rec in canonical:
            used.add(rec["source_frame_index"])
            fh.write(json.dumps({
                "canonical_frame_id": f"{vid}_C{rec['canonical_index']:06d}",
                "canonical_index": rec["canonical_index"],
                "time_seconds": rec["time_seconds"],
                "source_frame_id": f"{vid}_S{rec['source_frame_index']:06d}",
                "source_frame_index": rec["source_frame_index"],
                "source_pts_time": rec["source_pts_time"],
                "sample_kind": rec["sample_kind"],
                "duplicate_of": (f"{vid}_C{rec['duplicate_of']:06d}" if rec["duplicate_of"] is not None else None),
                "source_delta_s": rec["source_delta_s"],
                "fps_reference": FPS,
            }) + "\n")
    tmp_canon.replace(canonical_path)

    kinds = {}
    for rec in canonical:
        kinds[rec["sample_kind"]] = kinds.get(rec["sample_kind"], 0) + 1

    report = {
        "status": "complete" if not problems else "failed",
        "video_id": vid,
        "source_file": path.name,
        "source_bytes": path.stat().st_size,
        "source_sha256": sha256_file(path),
        "generated_at_utc": now_utc(),
        "duration_s": duration,
        "resolution": f"{vstream.get('width')}x{vstream.get('height')}",
        "source_codec": vstream.get("codec_name"),
        "source_pix_fmt": vstream.get("pix_fmt"),
        "declared_avg_frame_rate": vstream.get("avg_frame_rate"),
        "source_frame_count": len(files),
        "timestamps_parsed": len(ts),
        "canonical_positions": len(canonical),
        "canonical_sample_kinds": kinds,
        "source_frames_used_by_canonical": len(used),
        "source_frames_never_used": len(files) - len(used),
        "total_frame_bytes": total_bytes,
        "bytes_per_frame_mean": round(total_bytes / len(files), 1) if files else None,
        "decode_seconds": res["decode_seconds"],
        "problems": problems,
        "method": "single ffmpeg decode with -fps_mode passthrough and showinfo; PNG rgb24 lossless",
    }
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(
        f"[extract] {vid}: frames={len(files)} canonical={len(canonical)} "
        f"bytes={total_bytes/1e6:.1f}MB decode={res['decode_seconds']:.0f}s "
        f"status={report['status']}"
    )
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage 4b lossless frame extraction")
    ap.add_argument("--only", nargs="*", help="restrict to these video IDs")
    ap.add_argument("--force", action="store_true", help="re-extract even if complete")
    args = ap.parse_args()

    exts = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
    files = sorted(p for p in MEDIA.glob("*") if p.suffix.lower() in exts)
    if args.only:
        files = [f for f in files if f.stem in set(args.only)]
    if not files:
        print("NO MEDIA FOUND in", MEDIA)
        sys.exit(2)

    reports = []
    for p in files:
        reports.append(process_video(p, args.force))

    total = sum(r.get("total_frame_bytes") or 0 for r in reports)
    print(f"[extract] done: {len(reports)} video(s), {total/1e9:.2f} GB of PNG frames")


if __name__ == "__main__":
    main()
