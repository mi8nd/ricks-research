#!/usr/bin/env python
"""Stage 8a - Audio extraction with original timing preserved.

Copies the first audio stream to FLAC with no trimming, no resampling, no gain change,
no denoise. FLAC is used because it is lossless: the research must not analyse a
generation-lossy copy of the original waveform.

Records, per video: source codec, sample rate, channels, sample format, duration,
sync offset between audio and video start, and the SHA-256 of the extracted file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SETTINGS = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
MEDIA = PROJECT_ROOT / "research" / "original-media"
OUT = PROJECT_ROOT / "research" / "extracted-audio"
FFMPEG = SETTINGS["binaries"]["ffmpeg"]
FFPROBE = SETTINGS["binaries"]["ffprobe"]


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for block in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def probe(p: Path) -> dict:
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(p)],
        capture_output=True, text=True, encoding="utf-8", timeout=300,
    )
    return json.loads(r.stdout or "{}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage 8a audio extraction")
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    exts = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
    files = sorted(p for p in MEDIA.glob("*") if p.suffix.lower() in exts)
    if args.only:
        files = [f for f in files if f.stem in set(args.only)]
    if not files:
        print("NO MEDIA in", MEDIA)
        sys.exit(2)

    for src in files:
        vid = src.stem
        dst = OUT / f"{vid}.flac"
        rep_path = OUT / f"{vid}.audio-extraction.json"
        if dst.exists() and rep_path.exists() and not args.force:
            print(f"[audio] {vid}: exists, skipping")
            continue

        info = probe(src)
        astreams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
        vstreams = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
        if not astreams:
            rep = {
                "status": "unavailable",
                "video_id": vid,
                "reason": "source has no audio stream",
                "generated_at_utc": now_utc(),
                "has_audio": False,
            }
            rep_path.write_text(json.dumps(rep, indent=2), encoding="utf-8")
            print(f"[audio] {vid}: NO AUDIO STREAM (recorded)")
            continue

        a = astreams[0]
        cmd = [
            FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y",
            "-i", str(src),
            "-map", "0:a:0",
            "-c:a", "flac",
            "-compression_level", "8",
            str(dst),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=1800)
        if proc.returncode != 0:
            rep_path.write_text(json.dumps({
                "status": "failed", "video_id": vid, "generated_at_utc": now_utc(),
                "stderr": proc.stderr[-3000:],
            }, indent=2), encoding="utf-8")
            print(f"[audio] {vid}: FAILED {proc.stderr[-300:]}")
            continue

        out_info = probe(dst)
        ostreams = [s for s in out_info.get("streams", []) if s.get("codec_type") == "audio"]
        o = ostreams[0] if ostreams else {}
        rep = {
            "status": "complete",
            "video_id": vid,
            "generated_at_utc": now_utc(),
            "has_audio": True,
            "source": {
                "codec_name": a.get("codec_name"),
                "sample_rate_hz": _f(a.get("sample_rate")),
                "channels": a.get("channels"),
                "channel_layout": a.get("channel_layout"),
                "sample_fmt": a.get("sample_fmt"),
                "bit_rate_bps": _f(a.get("bit_rate")),
                "start_time_s": _f(a.get("start_time")),
                "duration_s": _f(a.get("duration")),
            },
            "output": {
                "file": dst.name,
                "codec_name": o.get("codec_name"),
                "sample_rate_hz": _f(o.get("sample_rate")),
                "channels": o.get("channels"),
                "sample_fmt": o.get("sample_fmt"),
                "duration_s": _f(o.get("duration")),
                "bytes": dst.stat().st_size,
                "sha256": sha256_file(dst),
            },
            "timing_preserved": {
                "resampled": _f(a.get("sample_rate")) != _f(o.get("sample_rate")),
                "trimmed": False,
                "gain_changed": False,
                "denoised": False,
                "note": "stream copy to lossless FLAC; the only transformation is lossless sample encoding",
            },
            "av_sync": {
                "audio_start_s": _f(a.get("start_time")),
                "video_start_s": _f(vstreams[0].get("start_time")) if vstreams else None,
                "offset_s": (
                    round((_f(a.get("start_time")) or 0) - (_f(vstreams[0].get("start_time")) or 0), 6)
                    if vstreams else None
                ),
            },
        }
        rep_path.write_text(json.dumps(rep, indent=2), encoding="utf-8")
        print(f"[audio] {vid}: {rep['output']['sample_rate_hz']} Hz, "
              f"{rep['output']['channels']} ch, {rep['output']['duration_s']} s")


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return v


if __name__ == "__main__":
    sys.exit(main())
