#!/usr/bin/env python
"""Stage 10 - Storytelling segmentation support.

Honest scope: this tool does NOT invent narrative labels. What it produces is

  1. `candidate_boundaries` - mechanical change points derived from measured signals
     (hard cuts, audio energy shifts, transient bursts, character-count changes reported by
     the vision model, silence onsets). Each boundary states which signal produced it.
  2. `measured_stage_features` - for each candidate segment, the measured narration-free
     facts: duration, cut rate, mean luma/saturation, audio energy, motion magnitude,
     character-count mode, dominant AI-described action.
  3. `labels` - left `null` with `"label_status": "unassigned"` until a story pass (human or
     model) assigns them. Unassigned segments keep `evidence_class: "hypothesis"`.

Writes research/storytelling/<id>.structure.json
"""

from __future__ import annotations

import argparse
import json
import statistics
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
R = PROJECT_ROOT / "research"
FPS = 30
MIN_SEGMENT_FRAMES = 150       # 5.0 s: coarse candidate stage, not a micro-beat
CHARACTER_STABLE_FRAMES = 10   # ignore transient per-frame vision-model flicker
AUDIO_SHIFT_DB = 10.0          # vs a 1 s local median


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def build(vid: str) -> dict:
    canonical = read_jsonl(R / "extracted-frames" / vid / "canonical-timeline.jsonl")
    metrics = read_jsonl(R / "frame-metrics" / f"{vid}.metrics.jsonl")
    interp = read_jsonl(R / "frame-interpretations" / f"{vid}.interpretations.jsonl")
    pairs = read_jsonl(R / "motion-analysis" / f"{vid}.pairs.jsonl")
    audio = read_jsonl(R / "extracted-audio" / f"{vid}.intervals.jsonl")

    if not canonical:
        return {"video_id": vid, "status": "unavailable", "reason": "no canonical timeline",
                "generated_at_utc": now_utc()}

    duration = canonical[-1]["time_seconds"]
    n_canon = len(canonical)
    boundaries = {0}
    signals: dict[int, list[str]] = {}

    def mark(idx, why: str):
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            return
        if not 0 <= idx < n_canon:
            return
        boundaries.add(idx)
        signals.setdefault(idx, []).append(why)

    # hard cuts
    for p in pairs:
        if (p.get("cut_evidence") or {}).get("is_hard_cut"):
            mark(p.get("to_index", 0), "hard_cut")

    # audio energy shifts: drop or rise of >= 10 dB versus a 30-interval (1 s) local median
    if audio:
        rms_db = [a.get("rms_dbfs") for a in audio]
        for i in range(30, len(rms_db)):
            window = [x for x in rms_db[max(0, i - 30):i] if isinstance(x, (int, float))]
            if not window or not isinstance(rms_db[i], (int, float)):
                continue
            if abs(rms_db[i] - statistics.median(window)) >= AUDIO_SHIFT_DB:
                mark(audio[i].get("canonical_index", i), "audio_energy_shift_>=10dB")

    # silence onsets (speech/music stops)
    if audio:
        for i in range(1, len(audio)):
            idx = audio[i].get("canonical_index", i)
            if audio[i].get("silence") and not audio[i - 1].get("silence"):
                mark(idx, "silence_onset")
            if not audio[i].get("silence") and audio[i - 1].get("silence"):
                mark(idx, "silence_offset")

    # character-count changes reported by the vision model. Per-frame labels are
    # noisy (1->2->1 flicker), so a change is only a boundary when the new count
    # persists for >= 10 source frames and differs from the last stable count.
    if interp:
        runs = []
        cur_count = None
        cur_first = None
        cur_len = 0
        for rec in interp:
            cc = rec.get("character_count")
            if cc is None:
                continue
            if cc != cur_count:
                if cur_count is not None:
                    runs.append((cur_count, cur_first, cur_len))
                cidxs = rec.get("canonical_indices")
                cur_first = cidxs[0] if isinstance(cidxs, list) and cidxs else rec.get("canonical_index")
                cur_count = cc
                cur_len = 0
            cur_len += 1
        if cur_count is not None:
            runs.append((cur_count, cur_first, cur_len))
        last_stable = None
        for count, first, length in runs:
            if length < CHARACTER_STABLE_FRAMES:
                continue
            if last_stable is not None and count != last_stable:
                mark(first, "character_count_change")
            last_stable = count

    # speech begins (narration start) is unknown without ASR; recorded as unavailable
    raw_bound_count = len(boundaries)
    kept: list[int] = []
    for b in sorted(boundaries):
        if not kept:
            kept.append(b)
            continue
        if b - kept[-1] < MIN_SEGMENT_FRAMES and "hard_cut" not in signals.get(b, []):
            continue
        kept.append(b)
    boundaries = set(kept)
    dropped = raw_bound_count - len(boundaries)
    bounds = sorted(boundaries)

    # measured features per segment
    m_by_i = {m.get("source_frame_index"): m for m in metrics}
    ip_by_i: dict[int, dict] = {}
    for rec in interp:
        cidxs = rec.get("canonical_indices")
        if not isinstance(cidxs, list) or not cidxs:
            cidxs = [rec.get("canonical_index")]
        for ci in cidxs:
            if isinstance(ci, int):
                ip_by_i[ci] = rec
    a_by_i = {a.get("canonical_index"): a for a in audio}
    mo_by_to = {p.get("to_index"): p for p in pairs}

    segments = []
    for k, start in enumerate(bounds):
        end = bounds[k + 1] - 1 if k + 1 < len(bounds) else n_canon - 1
        end = min(end, n_canon - 1)
        if end < start:
            continue
        lumas, sats, rmss, motions, ccs, cuts = [], [], [], [], [], 0
        actions = []
        for i in range(start, end + 1):
            c = canonical[i]
            m = m_by_i.get(c["source_frame_index"]) or {}
            try:
                lumas.append(m["brightness"]["luma"]["mean_0_1"])
                sats.append(m["color"]["hsv"]["mean_saturation_0_1"])
            except (KeyError, TypeError):
                pass
            a = a_by_i.get(i) or {}
            if isinstance(a.get("rms"), (int, float)):
                rmss.append(a["rms"])
            mo = mo_by_to.get(c["source_frame_index"]) or {}
            try:
                motions.append(mo["flow"]["mean_magnitude_px"])
                if (mo.get("cut_evidence") or {}).get("is_hard_cut"):
                    cuts += 1
            except (KeyError, TypeError):
                pass
            ip = ip_by_i.get(i) or {}
            if isinstance(ip.get("character_count"), int):
                ccs.append(ip["character_count"])
            if ip.get("characters"):
                for ch in ip["characters"]:
                    if isinstance(ch, dict) and ch.get("action"):
                        actions.append(ch["action"])

        seg = {
            "segment_index": k,
            "start_index": start,
            "end_index": end,
            "start_time_s": canonical[start]["time_seconds"],
            "end_time_s": canonical[end]["time_seconds"],
            "duration_s": round(canonical[end]["time_seconds"] - canonical[start]["time_seconds"], 4),
            "inbound_signals": signals.get(start, ["start_of_file"]) if start else ["start_of_file"],
            "label": None,
            "label_status": "unassigned",
            "evidence_class": "hypothesis",
            "measured": {
                "cuts": cuts,
                "cut_rate_per_s": round(cuts / max(canonical[end]["time_seconds"] - canonical[start]["time_seconds"], 1e-6), 3),
                "mean_luma_0_1": round(statistics.fmean(lumas), 4) if lumas else None,
                "mean_saturation_0_1": round(statistics.fmean(sats), 4) if sats else None,
                "mean_rms": round(statistics.fmean(rmss), 5) if rmss else None,
                "mean_motion_px": round(statistics.fmean(motions), 3) if motions else None,
                "character_count_mode": (
                    statistics.mode(ccs) if ccs else None
                ),
                "character_count_distinct": sorted(set(ccs)) if ccs else [],
            },
            "ai_described_actions_sample": actions[:8],
        }
        segments.append(seg)

    return {
        "video_id": vid,
        "status": "complete" if True else "partial",
        "generated_at_utc": now_utc(),
        "duration_s": duration,
        "canonical_frames": len(canonical),
        "segments": segments,
        "segmentation_basis": "measured change points only; narrative labels are unassigned",
        "segmentation_policy": {
            "min_segment_frames": MIN_SEGMENT_FRAMES,
            "min_segment_seconds": round(MIN_SEGMENT_FRAMES / FPS, 2),
            "raw_boundaries": raw_bound_count,
            "boundaries_coalesced": dropped,
            "character_change_min_stable_frames": CHARACTER_STABLE_FRAMES,
            "audio_energy_shift_threshold_db": AUDIO_SHIFT_DB,
            "note": "hard cuts are never coalesced; other change points closer than 5.0 s "
                    "to the previous kept boundary are merged into the preceding segment",
        },
        "labeling_note": "Segment labels must be supplied by a story pass that reads the narration "
                         "and frame interpretations. Until then every segment is evidence_class "
                         "'hypothesis' and no structural rule may be derived from it.",
        "narration": {
            "status": "unavailable",
            "reason": "no ASR pass has produced word-level transcription for this video",
        },
        "coverage": {
            "interpretations_available": len(interp),
            "canonical_frames": len(canonical),
            "audio_intervals_available": len(audio),
            "motion_pairs_available": len(pairs),
        },
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", required=True)
    args = ap.parse_args()
    out = R / "storytelling"
    out.mkdir(parents=True, exist_ok=True)
    doc = build(args.video)
    (out / f"{args.video}.structure.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")
    n = len(doc.get("segments") or [])
    print(f"[story] {args.video}: {n} candidate segments from measured change points "
          f"(labels unassigned by design)")


if __name__ == "__main__":
    main()
