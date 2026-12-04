#!/usr/bin/env python
"""Stage 11 - Cross-video comparison.

Computes descriptive statistics across all analysed videos, plus rank correlations against
public view counts. Every statistic carries its n. Correlations are reported with
`causation_claimed: false` and an explicit warning: public view counts cannot establish
that any technique caused popularity, and no audience-retention data is public.

Writes:
  research/cross-video-analysis/cross-video.json
  research/cross-video-analysis/production-specification.json  (evidence-gated)
"""

from __future__ import annotations

import json
import math
import statistics
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
R = PROJECT_ROOT / "research"
OUT = R / "cross-video-analysis"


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


def describe(xs: list[float]) -> dict | None:
    xs = [x for x in xs if isinstance(x, (int, float)) and not math.isnan(x)]
    if not xs:
        return None
    xs.sort()
    n = len(xs)

    def pct(p):
        if n == 1:
            return xs[0]
        idx = p * (n - 1)
        lo, hi = int(math.floor(idx)), int(math.ceil(idx))
        return xs[lo] + (xs[hi] - xs[lo]) * (idx - lo)

    return {
        "n": n,
        "mean": round(statistics.fmean(xs), 5),
        "median": round(statistics.median(xs), 5),
        "stdev": round(statistics.pstdev(xs), 5) if n > 1 else 0.0,
        "p10": round(pct(0.10), 5),
        "p90": round(pct(0.90), 5),
        "min": round(xs[0], 5),
        "max": round(xs[-1], 5),
    }


def spearman(a: list[float], b: list[float]) -> float | None:
    n = len(a)
    if n < 4 or n != len(b):
        return None

    def ranks(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        i = 0
        while i < len(v):
            j = i
            while j + 1 < len(v) and v[order[j + 1]] == v[order[i]]:
                j += 1
            avg = (i + j) / 2 + 1
            for k in range(i, j + 1):
                r[order[k]] = avg
            i = j + 1
        return r

    ra, rb = ranks(a), ranks(b)
    ma, mb = statistics.fmean(ra), statistics.fmean(rb)
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    den = math.sqrt(sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb))
    return round(num / den, 4) if den else None


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    ranking = read_json(R / "selected-videos" / "top20-ranking.json") or {"ranking": []}
    entries = ranking.get("ranking", [])

    per_video = []
    for e in entries:
        vid = e["video_id"]
        frames = len(read_jsonl(R / "extracted-frames" / vid / "canonical-timeline.jsonl"))
        metrics = read_jsonl(R / "frame-metrics" / f"{vid}.metrics.jsonl")
        interp = read_jsonl(R / "frame-interpretations" / f"{vid}.interpretations.jsonl")
        audio = read_json(R / "extracted-audio" / f"{vid}.audio-summary.json")
        shots = read_json(R / "motion-analysis" / f"{vid}.shots.json")
        story = read_json(R / "storytelling" / f"{vid}.structure.json")

        lumas, sats, sharp, edge = [], [], [], []
        for m in metrics:
            try:
                lumas.append(m["brightness"]["luma"]["mean_0_1"])
                sats.append(m["color"]["hsv"]["mean_saturation_0_1"])
                sharp.append(m["quality"]["sharpness"]["laplacian_variance"])
                edge.append(m["quality"]["edges"]["canny_edge_fraction"])
            except (KeyError, TypeError):
                pass

        chars = [i.get("character_count") for i in interp if isinstance(i.get("character_count"), int)]
        confs = [i.get("confidence") for i in interp if isinstance(i.get("confidence"), (int, float))]

        per_video.append({
            "video_id": vid,
            "rank": e.get("rank"),
            "view_count": e.get("view_count"),
            "duration_s": e.get("duration_seconds"),
            "canonical_frames": frames,
            "interpreted_frames": len(interp),
            "cut_rate_per_s": (shots or {}).get("cut_rate_per_second"),
            "shots_detected": (shots or {}).get("shots_detected"),
            "mean_flow_px": (shots or {}).get("mean_flow_magnitude_px"),
            "mean_luma": round(statistics.fmean(lumas), 4) if lumas else None,
            "mean_saturation": round(statistics.fmean(sats), 4) if sats else None,
            "mean_sharpness": round(statistics.fmean(sharp), 3) if sharp else None,
            "mean_edge_fraction": round(statistics.fmean(edge), 5) if edge else None,
            "mean_rms_dbfs": ((audio or {}).get("energy") or {}).get("mean_rms_dbfs"),
            "silent_fraction": ((audio or {}).get("silence") or {}).get("silent_fraction"),
            "transient_rate_per_s": ((audio or {}).get("transients") or {}).get("transient_rate_per_s"),
            "tempo_bpm": ((audio or {}).get("contextual") or {}).get("tempo_bpm"),
            "character_count_mode": statistics.mode(chars) if chars else None,
            "segments": len((story or {}).get("segments") or []),
            "mean_ai_confidence": round(statistics.fmean(confs), 4) if confs else None,
        })

    def col(k):
        return [p[k] for p in per_video if isinstance(p.get(k), (int, float))]

    stats = {
        "duration_s": describe(col("duration_s")),
        "canonical_frames": describe(col("canonical_frames")),
        "cut_rate_per_s": describe(col("cut_rate_per_s")),
        "shots_detected": describe(col("shots_detected")),
        "mean_flow_px": describe(col("mean_flow_px")),
        "mean_luma": describe(col("mean_luma")),
        "mean_saturation": describe(col("mean_saturation")),
        "mean_sharpness": describe(col("mean_sharpness")),
        "mean_edge_fraction": describe(col("mean_edge_fraction")),
        "mean_rms_dbfs": describe(col("mean_rms_dbfs")),
        "silent_fraction": describe(col("silent_fraction")),
        "transient_rate_per_s": describe(col("transient_rate_per_s")),
        "tempo_bpm": describe(col("tempo_bpm")),
        "mean_ai_confidence": describe(col("mean_ai_confidence")),
    }

    features = ["duration_s", "cut_rate_per_s", "mean_flow_px", "mean_luma", "mean_saturation",
                "mean_sharpness", "mean_edge_fraction", "mean_rms_dbfs", "silent_fraction",
                "transient_rate_per_s", "tempo_bpm"]
    correlations = []
    views = col("view_count")
    for f in features:
        a, b = [], []
        for p in per_video:
            if isinstance(p.get(f), (int, float)) and isinstance(p.get("view_count"), (int, float)):
                a.append(p[f])
                b.append(p["view_count"])
        rho = spearman(a, b)
        if rho is not None:
            correlations.append({
                "feature": f,
                "metric": "spearman_rho_vs_view_count",
                "coefficient": rho,
                "n": len(a),
                "causation_claimed": False,
                "note": "n is tiny; public view counts cannot establish causation",
            })

    analysed = [p for p in per_video if p["interpreted_frames"] > 0]
    doc = {
        "generated_at_utc": now_utc(),
        "method": "descriptive statistics across the selected videos; rank correlation "
                  "(Spearman) against lifetime public view count",
        "sample_size": len(per_video),
        "videos_with_ai_interpretations": len(analysed),
        "completeness": "incomplete" if len(per_video) < 20 or len(analysed) < len(per_video) else "complete",
        "descriptive_statistics": stats,
        "per_video": per_video,
        "shared_patterns": [],
        "shared_patterns_note": "Not populated: pattern claims require complete per-video analysis "
                                "and a stated frequency across videos.",
        "outliers": [],
        "correlations": correlations,
        "causation_note": "Public view counts alone do not establish causation and do not reveal "
                          "private audience-retention data. Every correlation here is exploratory.",
        "view_count_range": {"min": min(views) if views else None, "max": max(views) if views else None},
    }
    (OUT / "cross-video.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")

    # Production rules are emitted only when the evidence exists. With no complete frame-level
    # analysis there is nothing to cite, so the specification is explicitly empty rather than
    # guessed.
    spec = {
        "generated_at_utc": now_utc(),
        "rules": [],
        "unvalidated_assumptions": [
            "No production rule is emitted until measured evidence and per-frame AI "
            "interpretations exist for the supporting timestamps.",
        ],
        "gate": "Each future rule must cite video_id + timestamp + frame_id that resolve to real "
                "records; the validator enforces this.",
    }
    (OUT / "production-specification.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")

    print(f"[cross] {len(per_video)} videos, {len(correlations)} correlations, "
          f"completeness={doc['completeness']}")


if __name__ == "__main__":
    main()
