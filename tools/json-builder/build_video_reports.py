#!/usr/bin/env python
"""Build one consolidated research report per analysed video.

The report is a deterministic digest of the per-video artifacts already produced by
stages 4-10. It never re-interprets pixels and never invents findings: every field is
either copied from a measured artifact, counted, or explicitly marked unavailable.

Writes:
  research/video-reports/<video_id>.report.json
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
R = PROJECT_ROOT / "research"
OUT = R / "video-reports"


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def read_jsonl(p: Path) -> list[dict]:
    if not p.exists():
        return []
    out = []
    with p.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return out


def mean(xs: list[float]) -> float | None:
    xs = [x for x in xs if isinstance(x, (int, float))]
    return round(statistics.fmean(xs), 4) if xs else None


def median(xs: list[float]) -> float | None:
    xs = [x for x in xs if isinstance(x, (int, float))]
    return round(statistics.median(xs), 4) if xs else None


def selection() -> list[dict]:
    sel = read_json(R / "selected-videos" / "analysis-selection.json")
    if sel and sel.get("ranking"):
        return sel["ranking"]
    ranking = read_json(R / "selected-videos" / "top20-ranking.json") or {}
    return ranking.get("ranking", [])


def build(vid: str, entry: dict | None = None) -> dict:
    entry = entry or next((e for e in selection() if e["video_id"] == vid), {})
    canonical = read_jsonl(R / "extracted-frames" / vid / "canonical-timeline.jsonl")
    manifest = read_jsonl(R / "extracted-frames" / vid / "frames.manifest.jsonl")
    extraction = read_json(R / "extracted-frames" / vid / "extraction-report.json") or {}
    metrics = read_jsonl(R / "frame-metrics" / f"{vid}.metrics.jsonl")
    interp = read_jsonl(R / "frame-interpretations" / f"{vid}.interpretations.jsonl")
    intervals = read_jsonl(R / "extracted-audio" / f"{vid}.intervals.jsonl")
    audio = read_json(R / "extracted-audio" / f"{vid}.audio-summary.json") or {}
    pairs = read_jsonl(R / "motion-analysis" / f"{vid}.pairs.jsonl")
    shots = read_json(R / "motion-analysis" / f"{vid}.shots.json") or {}
    story = read_json(R / "storytelling" / f"{vid}.structure.json") or {}
    sheets = read_json(R / "contact-sheets" / vid / "_sheets-manifest.json") or {}

    lumas, sats, sharps, edges, warms, cool, darks, thick = [], [], [], [], [], [], [], []
    for m in metrics:
        try:
            lumas.append(m["brightness"]["luma"]["mean_0_1"])
            sats.append(m["color"]["hsv"]["mean_saturation_0_1"])
            sharps.append(m["quality"]["sharpness"]["laplacian_variance"])
            edges.append(m["quality"]["edges"]["canny_edge_fraction"])
            warms.append(m["color"]["warm_cool"]["warm_fraction"])
            cool.append(m["color"]["warm_cool"]["cool_fraction"])
            darks.append(m["outlines"]["dark_pixel_fraction"]["value"])
            thick.append(m["outlines"]["outline_thickness"]["mean_px"])
        except (KeyError, TypeError):
            pass

    char_counts: Counter[int] = Counter()
    confs = []
    for rec in interp:
        if isinstance(rec.get("character_count"), int):
            char_counts[rec["character_count"]] += 1
        if isinstance(rec.get("confidence"), (int, float)):
            confs.append(rec["confidence"])

    verdicts = Counter()
    local = []
    flow = []
    for p in pairs:
        if p.get("status") == "failed":
            continue
        v = (p.get("camera_vs_scene") or {}).get("verdict")
        if v:
            verdicts[v] += 1
        l = (p.get("local_motion") or {}).get("mean_residual_px")
        if isinstance(l, (int, float)):
            local.append(l)
        f = (p.get("flow") or {}).get("mean_magnitude_px")
        if isinstance(f, (int, float)):
            flow.append(f)

    ai_samples = []
    if interp:
        n = len(interp)
        picks = sorted({round(i * (n - 1) / 4) for i in range(5)}) if n > 1 else [0]
        for i in picks:
            rec = interp[i]
            ai_samples.append({
                "frame_id": rec.get("frame_id"),
                "time_seconds": rec.get("time_seconds"),
                "scene_description": rec.get("scene_description"),
                "character_count": rec.get("character_count"),
                "confidence": rec.get("confidence"),
            })

    segments = story.get("segments") or []
    source_frames = len(manifest) or extraction.get("source_frame_count") or 0
    canonical_n = extraction.get("canonical_positions") or len(canonical)

    coverage = {
        "source_frames_expected": extraction.get("source_frame_count"),
        "source_frames_extracted": len(manifest),
        "canonical_positions_expected": canonical_n,
        "canonical_positions_present": len(canonical),
        "numeric_metric_records": len(metrics),
        "ai_interpretation_records": len(interp),
        "audio_intervals_expected": audio.get("expected_intervals"),
        "audio_intervals_present": len(intervals),
        "motion_pairs_expected": max(source_frames - 1, 0),
        "motion_pairs_present": len(pairs),
        "story_segments": len(segments),
        "contact_sheet_pages": (sheets.get("sheets")
                               if isinstance(sheets.get("sheets"), int)
                               else len(sheets.get("sheets") or [])),
    }
    missing = []
    if coverage["source_frames_expected"] not in (None, len(manifest)):
        missing.append("source frames")
    if canonical_n != len(canonical):
        missing.append("canonical positions")
    if source_frames and len(metrics) != source_frames:
        missing.append("numeric metrics")
    if source_frames and len(interp) != source_frames:
        missing.append("AI interpretations")
    exp = coverage["audio_intervals_expected"]
    if exp is not None and len(intervals) != exp:
        missing.append("audio intervals")
    if max(source_frames - 1, 0) != len(pairs):
        missing.append("motion pairs")
    if not segments:
        missing.append("story segments")

    report = {
        "report_version": "1.0.0",
        "generated_at_utc": now_utc(),
        "video_id": vid,
        "rank": entry.get("rank"),
        "status": "complete" if not missing else "incomplete",
        "missing": missing,
        "metadata": {
            "title": entry.get("title"),
            "url": entry.get("url"),
            "published_at": entry.get("published_at"),
            "view_count": entry.get("view_count"),
            "like_count": entry.get("like_count"),
            "comment_count": entry.get("comment_count"),
            "duration_seconds": entry.get("duration_seconds"),
            "source_resolution": entry.get("source_resolution"),
            "original_fps": entry.get("original_fps"),
            "rank": entry.get("rank"),
            "original_rank": entry.get("original_rank"),
        },
        "coverage": coverage,
        "visual": {
            "evidence_class": "measured",
            "mean_luma_0_1": mean(lumas),
            "mean_saturation_0_1": mean(sats),
            "mean_sharpness_laplacian_variance": mean(sharps),
            "mean_canny_edge_fraction": mean(edges),
            "mean_warm_fraction": mean(warms),
            "mean_cool_fraction": mean(cool),
            "mean_dark_pixel_fraction": mean(darks),
            "mean_outline_thickness_px": mean(thick),
            "luma_note": "display-referred, not photometric",
        },
        "ai_interpretation": {
            "evidence_class": "ai_interpretation",
            "provider": interp[0].get("provider") if interp else None,
            "model": interp[0].get("model") if interp else None,
            "mean_confidence": mean(confs),
            "character_count_distribution": dict(char_counts.most_common()),
            "samples": ai_samples,
            "narration": story.get("narration") or {
                "status": "unavailable",
                "reason": "no ASR pass has produced word-level transcription",
            },
        },
        "audio": {
            "evidence_class": "measured",
            "status": audio.get("status"),
            "sample_rate_hz": audio.get("sample_rate_hz"),
            "channels": audio.get("channels"),
            "energy": audio.get("energy"),
            "silence": audio.get("silence"),
            "transients": audio.get("transients"),
            "tempo_bpm": (audio.get("contextual") or {}).get("tempo_bpm"),
            "voice": audio.get("voice"),
        },
        "motion": {
            "evidence_class": "measured",
            "shots_detected": shots.get("shots_detected"),
            "hard_cuts": len(shots.get("hard_cuts") or []),
            "cut_rate_per_s": shots.get("cut_rate_per_second"),
            "mean_flow_px": shots.get("mean_flow_magnitude_px"),
            "median_flow_px": shots.get("median_flow_magnitude_px"),
            "mean_local_residual_px": mean(local),
            "median_local_residual_px": median(local),
            "camera_vs_scene_verdicts": dict(verdicts),
            "method_note": "flow pixels are display-space at the analysis width; camera-vs-object "
                           "separation is uncertain for flat 2-D art",
        },
        "story": {
            "evidence_class": "hypothesis",
            "segmentation_basis": story.get("segmentation_basis"),
            "segmentation_policy": story.get("segmentation_policy"),
            "labeling_note": story.get("labeling_note"),
            "segments": segments,
        },
        "artifacts": {
            "metadata_ffprobe": f"research/metadata/{vid}.ffprobe.json",
            "canonical_timeline": f"research/extracted-frames/{vid}/canonical-timeline.jsonl",
            "frame_manifest": f"research/extracted-frames/{vid}/frames.manifest.jsonl",
            "frame_metrics": f"research/frame-metrics/{vid}.metrics.jsonl",
            "frame_interpretations": f"research/frame-interpretations/{vid}.interpretations.jsonl",
            "audio_intervals": f"research/extracted-audio/{vid}.intervals.jsonl",
            "motion_pairs": f"research/motion-analysis/{vid}.pairs.jsonl",
            "motion_shots": f"research/motion-analysis/{vid}.shots.json",
            "story_structure": f"research/storytelling/{vid}.structure.json",
        },
        "limitations": [
            "Luminance is display-referred, not a photometric measurement.",
            "Camera-vs-object motion is indeterminate in flat 2-D art.",
            "Narration/word timings are unavailable without an ASR pass.",
            "Narrative segment labels are unassigned; boundaries are measured change points.",
        ],
    }
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="Build per-video research reports")
    ap.add_argument("--video", help="single video id; omit to build all selected videos")
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    entries = selection()
    targets = [e for e in entries if not args.video or e["video_id"] == args.video]
    if args.video and not targets:
        print(f"[video-reports] unknown video id: {args.video}")
        return 2
    for e in targets:
        vid = e["video_id"]
        doc = build(vid, e)
        (OUT / f"{vid}.report.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")
        print(f"[video-reports] {vid}: {doc['status']} "
              f"({doc['coverage']['ai_interpretation_records']} interpretations, "
              f"{doc['coverage']['story_segments']} segments)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
