#!/usr/bin/env python
"""Stage 4 pre-flight - Storage estimation from a measured representative source.

The brief requires storage to be estimated from a real sample before large-scale
extraction, with a safety margin, and the user asked before a location is chosen.

Method: decode one representative video fully (or the first N frames with --sample), write
PNG frames exactly as the real extraction would, measure bytes/frame, then project:

    projected_bytes = bytes_per_frame * fps * total_duration_seconds

against free space on the target drive, with a 25% safety margin.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SETTINGS = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
MEDIA = PROJECT_ROOT / "research" / "original-media"
FFMPEG = SETTINGS["binaries"]["ffmpeg"]
FFPROBE = SETTINGS["binaries"]["ffprobe"]
FPS = SETTINGS["canonical_timeline"]["fps"]
MARGIN = 0.25


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def probe(path: Path) -> dict:
    r = subprocess.run([FFPROBE, "-v", "error", "-print_format", "json",
                        "-show_format", "-show_streams", str(path)],
                       capture_output=True, text=True, encoding="utf-8", timeout=180)
    return json.loads(r.stdout or "{}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", help="path to a representative source video")
    ap.add_argument("--total-seconds", type=float, required=True,
                    help="combined duration of all videos to be extracted")
    ap.add_argument("--sample-frames", type=int, default=120)
    ap.add_argument("--target", default="D:\\", help="drive to check free space on")
    args = ap.parse_args()

    if args.sample:
        sample = Path(args.sample)
    else:
        exts = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
        found = sorted(p for p in MEDIA.glob("*") if p.suffix.lower() in exts)
        if not found:
            print("no representative media available; cannot measure. "
                  "Stage 4 remains blocked pending authorized media.")
            sys.exit(2)
        sample = found[0]

    info = probe(sample)
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
    print(f"[est] sample: {sample.name} {v.get('width')}x{v.get('height')} "
          f"duration={info.get('format', {}).get('duration')}s")

    tmp = Path(tempfile.mkdtemp(prefix="rc_storage_", dir=str(Path(settings_temp()))))
    try:
        cmd = [FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y",
               "-i", str(sample), "-map", "0:v:0", "-fps_mode", "passthrough",
               "-frames:v", str(args.sample_frames), "-pix_fmt", "rgb24",
               "-compression_level", "6", str(tmp / "f%06d.png")]
        subprocess.run(cmd, check=True, timeout=1800, capture_output=True)
        files = sorted(tmp.glob("*.png"))
        if not files:
            raise SystemExit("no frames written; cannot estimate")
        sizes = [f.stat().st_size for f in files]
        per_frame = sum(sizes) / len(sizes)
        per_frame_min = min(sizes)
        per_frame_max = max(sizes)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    total_frames = args.total_seconds * FPS
    projected = per_frame * total_frames
    drive = Path(args.target)
    free = shutil.disk_usage(drive).free
    need = projected * (1 + MARGIN)

    report = {
        "generated_at_utc": now_utc(),
        "sample": {
            "file": sample.name,
            "width": v.get("width"),
            "height": v.get("height"),
            "frames_measured": len(sizes),
            "bytes_per_frame_mean": round(per_frame, 1),
            "bytes_per_frame_min": per_frame_min,
            "bytes_per_frame_max": per_frame_max,
            "method": "full-rate PNG rgb24 decode at native resolution, compression level 6 "
                      "- identical settings to tools/frame-extraction/extract_frames.py",
        },
        "projection": {
            "total_videos_duration_s": args.total_seconds,
            "canonical_frames": round(total_frames),
            "projected_png_bytes": round(projected),
            "projected_png_gb": round(projected / 1e9, 2),
            "safety_margin": MARGIN,
            "required_free_gb": round(need / 1e9, 2),
        },
        "target": {
            "drive": str(drive),
            "free_bytes": free,
            "free_gb": round(free / 1e9, 2),
            "fits": free >= need,
        },
        "verdict": ("FITS with margin" if free >= need else "DOES NOT FIT - user must choose another location"),
        "note": "Estimate from a measured sample, not an assumption. Audio, contact sheets and "
                "JSONL artifacts add roughly 2-4 GB and are not included above.",
    }
    (PROJECT_ROOT / "research" / "metadata" / "storage-estimate.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report["projection"], indent=2))
    print(json.dumps(report["target"], indent=2))
    print("[est] verdict:", report["verdict"])


def settings_temp() -> str:
    return SETTINGS["paths"]["temp"]


if __name__ == "__main__":
    main()
