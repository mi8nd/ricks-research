#!/usr/bin/env python
"""Stage 4a - Media inspection with ffprobe.

Produces, per selected video:
  research/metadata/<id>.ffprobe.json   raw -show_streams/-show_format/-show_frames
  research/metadata/<id>.streams.json   normalised summary + integrity findings

It answers, from measurement rather than assumption:
  * container, video/audio codecs, pixel format, resolution, colour metadata
  * declared vs measured frame rate
  * variable-frame-rate evidence (inter-frame pts interval distribution)
  * per-frame presentation timestamps (the ground truth for frame mapping)
  * audio sample rate / channels / codec / duration
  * whether audio and video durations agree

No media is downloaded here. It inspects files already present in
research/original-media/.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SETTINGS = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
MEDIA = PROJECT_ROOT / "research" / "original-media"
META = PROJECT_ROOT / "research" / "metadata"
FFPROBE = SETTINGS["binaries"]["ffprobe"]
FPS = SETTINGS["canonical_timeline"]["fps"]


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_json(cmd: list[str], timeout: int = 300) -> dict:
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed rc={proc.returncode}: {proc.stderr[-1500:]}")
    return json.loads(proc.stdout)


def ffprobe_full(path: Path) -> dict:
    return run_json(
        [
            FFPROBE, "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", "-show_frames",
            str(path),
        ],
        timeout=900,
    )


def classify_frame_rate(intervals: list[float], declared: float | None) -> dict:
    """Decide, from measured pts deltas, whether the source is CFR or VFR."""
    if not intervals:
        return {"mode": "unknown", "reason": "no inter-frame intervals available"}
    uniq = sorted({round(v, 6) for v in intervals})
    mean = statistics.fmean(intervals)
    med = statistics.median(intervals)
    stdev = statistics.pstdev(intervals) if len(intervals) > 1 else 0.0
    # CFR test: every interval within 1/4 frame of the median
    tol = med * 0.25
    drift = max(abs(v - med) for v in intervals)
    is_cfr = drift <= tol
    return {
        "mode": "CFR" if is_cfr else "VFR",
        "declared_fps": declared,
        "measured_mean_fps": (1.0 / mean) if mean else None,
        "measured_median_fps": (1.0 / med) if med else None,
        "interval_mean_s": mean,
        "interval_median_s": med,
        "interval_stdev_s": stdev,
        "interval_min_s": min(intervals),
        "interval_max_s": max(intervals),
        "distinct_intervals": len(uniq),
        "distinct_interval_values": uniq[:12],
        "cfr_tolerance_s": tol,
        "max_deviation_from_median_s": drift,
        "method": "population stdev and max deviation of consecutive frame pts deltas; "
                  "CFR if every delta is within 25% of the median delta",
    }


def summarise(path: Path, raw: dict) -> dict:
    streams = raw.get("streams", [])
    fmt = raw.get("format", {})
    vstreams = [s for s in streams if s.get("codec_type") == "video"]
    astreams = [s for s in streams if s.get("codec_type") == "audio"]
    # ffprobe places -show_frames output under "frames"; it includes audio and subtitle
    # frames too, so filter to the first video stream only.
    frames = raw.get("frames")
    if frames is not None:
        vindex = vstreams[0].get("index") if vstreams else None
        frames = [f for f in frames
                  if f.get("media_type", "video") == "video"
                  and (vindex is None or f.get("stream_index", vindex) == vindex)
                  and "pts_time" in f]
    else:
        frames = [s for s in streams if "pts_time" in s]

    out: dict = {
        "video_file": path.name,
        "video_file_bytes": path.stat().st_size,
        "sha256_pending": True,
        "inspected_at_utc": now_utc(),
        "ffprobe_version": run_text([FFPROBE, "-version"]).splitlines()[0],
        "container": {
            "format_name": fmt.get("format_name"),
            "format_long_name": fmt.get("format_long_name"),
            "duration_s": _f(fmt.get("duration")),
            "size_bytes": _f(fmt.get("size")),
            "bit_rate_bps": _f(fmt.get("bit_rate")),
            "nb_streams": fmt.get("nb_streams"),
            "tags": fmt.get("tags"),
        },
        "video_streams": [],
        "audio_streams": [],
        "frame_timeline": None,
        "integrity": {},
    }

    for s in vstreams:
        out["video_streams"].append({
            "index": s.get("index"),
            "codec_name": s.get("codec_name"),
            "codec_long_name": s.get("codec_long_name"),
            "profile": s.get("profile"),
            "pix_fmt": s.get("pix_fmt"),
            "width": s.get("width"),
            "height": s.get("height"),
            "coded_width": s.get("coded_width"),
            "coded_height": s.get("coded_height"),
            "sample_aspect_ratio": s.get("sample_aspect_ratio"),
            "display_aspect_ratio": s.get("display_aspect_ratio"),
            "r_frame_rate": s.get("r_frame_rate"),
            "avg_frame_rate": s.get("avg_frame_rate"),
            "time_base": s.get("time_base"),
            "duration_s": _f(s.get("duration")),
            "nb_frames": _f(s.get("nb_frames")),
            "bit_rate_bps": _f(s.get("bit_rate")),
            "color_range": s.get("color_range"),
            "color_space": s.get("color_space"),
            "color_transfer": s.get("color_transfer"),
            "color_primaries": s.get("color_primaries"),
            "field_order": s.get("field_order"),
            "has_b_frames": s.get("has_b_frames"),
            "level": s.get("level"),
        })

    for s in astreams:
        out["audio_streams"].append({
            "index": s.get("index"),
            "codec_name": s.get("codec_name"),
            "codec_long_name": s.get("codec_long_name"),
            "sample_rate_hz": _f(s.get("sample_rate")),
            "channels": s.get("channels"),
            "channel_layout": s.get("channel_layout"),
            "duration_s": _f(s.get("duration")),
            "bit_rate_bps": _f(s.get("bit_rate")),
            "start_time_s": _f(s.get("start_time")),
        })

    if frames:
        pts = [float(f["pts_time"]) for f in frames]
        tbs = [float(f.get("duration_time")) for f in frames if f.get("duration_time") not in (None, "N/A")]
        intervals = [round(b - a, 6) for a, b in zip(pts, pts[1:]) if b > a]
        declared = None
        if vstreams:
            declared = _ratio(vstreams[0].get("avg_frame_rate"))
        timeline = {
            "decoded_frame_count": len(frames),
            "first_pts_time_s": pts[0],
            "last_pts_time_s": pts[-1],
            "span_s": pts[-1] - pts[0],
            "keyframe_count": sum(1 for f in frames if f.get("key_frame") == 1),
            "frame_rate_analysis": classify_frame_rate(intervals, declared),
            "duration_time_values": sorted({round(float(t), 6) for t in tbs})[:10],
        }
        timeline["canonical"] = {
            "fps": FPS,
            "expected_positions": _expected_positions(out["container"]["duration_s"], pts[-1]),
            "positions_from_span": int(round((pts[-1] - pts[0]) * FPS)),
        }
        out["frame_timeline"] = timeline

        # integrity findings
        dup = len(pts) - len(set(pts))
        gaps = [d for d in intervals if d > (1.0 / FPS) * 3]
        out["integrity"] = {
            "duplicate_pts_count": dup,
            "monotonic_pts": all(b >= a for a, b in zip(pts, pts[1:])),
            "gaps_over_3_canonical_intervals": len(gaps),
            "gaps": [round(g, 6) for g in gaps[:20]],
            "implied_fps_from_count": (
                round(len(frames) / (pts[-1] - pts[0]), 4) if pts[-1] > pts[0] else None
            ),
        }

    # audio/video duration agreement
    if astreams and vstreams:
        ad = _f(astreams[0].get("duration_s")) or _f(astreams[0].get("duration_s"))
        vd = _f(vstreams[0].get("duration_s"))
        out["integrity"]["audio_video_duration_delta_s"] = (
            round(ad - vd, 6) if (ad is not None and vd is not None) else None
        )

    return out


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return v


def _ratio(v):
    if not v or v == "0/0":
        return None
    try:
        n, d = v.split("/")
        return float(n) / float(d) if float(d) else None
    except Exception:
        return None


def _expected_positions(container_duration, last_pts) -> int | None:
    import math
    dur = None
    try:
        dur = float(container_duration)
    except (TypeError, ValueError):
        pass
    if dur is None:
        dur = float(last_pts)
    return int(math.ceil(dur * FPS - 1e-9))


def run_text(cmd: list[str]) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=120).stdout


def list_media() -> list[Path]:
    exts = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi"}
    return sorted(p for p in MEDIA.glob("*") if p.suffix.lower() in exts)


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage 4a media inspection")
    ap.add_argument("--only", nargs="*", help="restrict to these video IDs")
    args = ap.parse_args()

    META.mkdir(parents=True, exist_ok=True)
    files = list_media()
    if args.only:
        files = [f for f in files if f.stem in set(args.only)]
    if not files:
        print("NO MEDIA FOUND in", MEDIA)
        print("Stage 4 is blocked until authorized source media is present (PROJECT_MAP D1).")
        sys.exit(2)

    summary_all = {}
    for path in files:
        print(f"[inspect] {path.name} ({path.stat().st_size/1e6:.1f} MB)")
        raw = ffprobe_full(path)
        (META / f"{path.stem}.ffprobe.json").write_text(
            json.dumps(raw, ensure_ascii=False), encoding="utf-8"
        )
        summary = summarise(path, raw)
        (META / f"{path.stem}.streams.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        ft = summary.get("frame_timeline") or {}
        print(
            f"    frames={ft.get('decoded_frame_count')} "
            f"fps_mode={(ft.get('frame_rate_analysis') or {}).get('mode')} "
            f"measured={(ft.get('frame_rate_analysis') or {}).get('measured_mean_fps')} "
            f"res={(summary['video_streams'] or [{}])[0].get('width')}x"
            f"{(summary['video_streams'] or [{}])[0].get('height')}"
        )
        summary_all[path.stem] = {
            "frames": ft.get("decoded_frame_count"),
            "mode": (ft.get("frame_rate_analysis") or {}).get("mode"),
            "resolution": f"{(summary['video_streams'] or [{}])[0].get('width')}x"
                          f"{(summary['video_streams'] or [{}])[0].get('height')}",
        }

    (META / "_inspection-index.json").write_text(
        json.dumps({"generated_at_utc": now_utc(), "videos": summary_all}, indent=2),
        encoding="utf-8",
    )
    print(f"[inspect] {len(files)} video(s) inspected")


if __name__ == "__main__":
    main()
