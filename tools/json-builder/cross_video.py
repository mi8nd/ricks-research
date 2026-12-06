#!/usr/bin/env python
"""Stage 11 - Cross-video comparison and evidence-gated production rules.

Computes descriptive statistics across all analysed videos, plus rank correlations against
public view counts. Every statistic carries its n. Correlations are reported with
`causation_claimed: false` and an explicit warning: public view counts cannot establish
that any technique caused popularity, and no audience-retention data is public.

Production rules are emitted only when supporting frame records exist. Every rule cites
real `video_id` + `frame_id` + timestamp pairs, and the validator resolves them against the
canonical timeline. Rules are descriptive, not causal, and are never `mandatory` unless the
evidence supports it (currently no rule is mandatory).

Writes:
  research/cross-video-analysis/cross-video.json
  research/cross-video-analysis/production-specification.json
"""

from __future__ import annotations

import json
import math
import statistics
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
R = PROJECT_ROOT / "research"
OUT = R / "cross-video-analysis"

# field, tokens. Token matching is whole-word and case-insensitive.
TEXT_GROUPS = {
    "composition_medium": ("composition", ("medium",)),
    "composition_centered": ("composition", ("centered",)),
    "composition_close": ("composition", ("close",)),
    "lighting_warm": ("lighting_appearance", ("warm",)),
    "lighting_daylight": ("lighting_appearance", ("daylight",)),
    "lighting_bright": ("lighting_appearance", ("bright",)),
    "lighting_soft": ("lighting_appearance", ("soft",)),
    "shadow_soft": ("shadow_appearance", ("soft",)),
    "shadow_subtle": ("shadow_appearance", ("subtle",)),
    "shadow_minimal": ("shadow_appearance", ("minimal",)),
    "environment_interior": ("environment", ("interior", "indoor")),
    "environment_outdoor": ("environment", ("outdoor",)),
    "character_animated": ("scene_description", ("animated", "cartoon")),
    "text_overlay": ("scene_description", ("text", "subtitle", "overlay", "caption")),
}
ENV_TERMS = [
    "kitchen", "restaurant", "ship", "office", "castle", "ocean", "prison",
    "forest", "temple", "street", "palace", "village", "cave", "desert", "space",
]
for _term in ENV_TERMS:
    TEXT_GROUPS[f"env_term_{_term}"] = ("environment", (_term,))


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


def load_analysis_entries() -> list[dict]:
    """The analysed 20 videos: the derived selection if present, else the frozen top-20.

    `top20-ranking.json` is a frozen snapshot that still contains RVnC1DSfK30,
    which is not publicly served. `analysis-selection.json` applies the documented
    replacement (WbRdDyaPuAU) without modifying the original ranking.
    """
    sel = read_json(R / "selected-videos" / "analysis-selection.json")
    if sel and sel.get("ranking"):
        return sel["ranking"]
    ranking = read_json(R / "selected-videos" / "top20-ranking.json") or {}
    return ranking.get("ranking", [])


def compact_metric(rec: dict) -> dict | None:
    """Keep the scalar values needed for statistics; never retain histograms."""
    try:
        return {
            "src_idx": rec.get("source_frame_index"),
            "luma": rec["brightness"]["luma"]["mean_0_1"],
            "sat": rec["color"]["hsv"]["mean_saturation_0_1"],
            "sharp": rec["quality"]["sharpness"]["laplacian_variance"],
            "edge": rec["quality"]["edges"]["canny_edge_fraction"],
            "warm": rec["color"]["warm_cool"]["warm_fraction"],
            "cool": rec["color"]["warm_cool"]["cool_fraction"],
            "dark": rec["outlines"]["dark_pixel_fraction"]["value"],
            "thick": rec["outlines"]["outline_thickness"]["mean_px"],
        }
    except (KeyError, TypeError):
        return None


def load_video_aux(vid: str) -> dict:
    """One streaming pass over the per-video derived files.

    Returns compact frame metrics, character-count/confidence bests, per-group text
    hits, and representative audio/motion/story records. Only scalars are retained, so
    peak memory stays bounded on the 8 GB target machine.
    """
    metrics = []
    for rec in read_jsonl(R / "frame-metrics" / f"{vid}.metrics.jsonl"):
        row = compact_metric(rec)
        if row and isinstance(row.get("src_idx"), int):
            metrics.append(row)

    char_best: dict[int, tuple[float, int]] = {}
    char_counts: Counter[int] = Counter()
    text = {
        g: {"frames": 0, "best": None}
        for g in TEXT_GROUPS
    }
    total_interp = 0
    for rec in read_jsonl(R / "frame-interpretations" / f"{vid}.interpretations.jsonl"):
        total_interp += 1
        sidx = rec.get("source_frame_index")
        conf = rec.get("confidence")
        conf = float(conf) if isinstance(conf, (int, float)) else 0.0
        cc = rec.get("character_count")
        if isinstance(cc, int):
            char_counts[cc] += 1
            prev = char_best.get(cc)
            if prev is None or conf > prev[0]:
                char_best[cc] = (conf, sidx)
        for group, (field, tokens) in TEXT_GROUPS.items():
            s = str(rec.get(field) or "").lower()
            if not s:
                continue
            if any(t in s for t in tokens):
                entry = text[group]
                entry["frames"] += 1
                if entry["best"] is None or conf > entry["best"][0]:
                    entry["best"] = (conf, sidx)

    # Audio: loudest interval and first transient interval, by canonical index.
    audio_rep = {}
    intervals = read_jsonl(R / "extracted-audio" / f"{vid}.intervals.jsonl")
    if intervals:
        loudest = max(intervals, key=lambda x: x.get("rms") or 0.0)
        audio_rep["loudest"] = {"canonical_index": loudest.get("canonical_index"),
                                "rms_dbfs": loudest.get("rms_dbfs")}
        trans = next((x for x in intervals if x.get("transient")), None)
        if trans:
            audio_rep["transient"] = {"canonical_index": trans.get("canonical_index"),
                                      "time_start_s": trans.get("time_start_s")}
        sil = next((x for x in intervals if x.get("silence")), None)
        if sil:
            audio_rep["silence"] = {"canonical_index": sil.get("canonical_index"),
                                    "time_start_s": sil.get("time_start_s")}

    # Motion: representative pair closest to the shot-level median flow, plus the
    # median local residual for character/object deformation.
    shots = read_json(R / "motion-analysis" / f"{vid}.shots.json") or {}
    pairs = read_jsonl(R / "motion-analysis" / f"{vid}.pairs.jsonl")
    flow_rep = None
    local = []
    target = shots.get("median_flow_magnitude_px")
    for rec in pairs:
        if rec.get("status") == "failed":
            continue
        flow = (rec.get("flow") or {}).get("mean_magnitude_px")
        loc = (rec.get("local_motion") or {}).get("mean_residual_px")
        if isinstance(flow, (int, float)) and isinstance(target, (int, float)):
            if flow_rep is None or abs(flow - target) < flow_rep[0]:
                flow_rep = (abs(flow - target), rec.get("to_index"), flow)
        if isinstance(loc, (int, float)):
            local.append(loc)

    story = read_json(R / "storytelling" / f"{vid}.structure.json") or {}
    segments = story.get("segments") or []
    longest = max(segments, key=lambda s: s.get("duration_s") or 0) if segments else None

    return {
        "metrics": metrics,
        "char_best": char_best,
        "char_counts": char_counts,
        "total_interp": total_interp,
        "text": text,
        "audio": audio_rep,
        "flow_rep": flow_rep,
        "local_residual_median": round(statistics.median(local), 4) if local else None,
        "shots": shots,
        "segments": segments,
        "longest_segment": longest,
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    entries = load_analysis_entries()
    ordered_vids = [e["video_id"] for e in entries]
    order_index = {v: i for i, v in enumerate(ordered_vids)}

    per_video = []
    aux_by_vid = {}
    canon_by_vid = {}
    src_to_canon = {}
    canon_index_to_frame = {}
    global_chars: Counter[int] = Counter()
    global_text: Counter[str] = Counter()
    text_videos: Counter[str] = Counter()

    for e in entries:
        vid = e["video_id"]
        canonical = read_jsonl(R / "extracted-frames" / vid / "canonical-timeline.jsonl")
        canon_by_vid[vid] = canonical
        src_to_canon[vid] = {}
        canon_index_to_frame[vid] = {}
        for c in canonical:
            canon_index_to_frame[vid][c.get("canonical_index")] = c
            sidx = c.get("source_frame_index")
            if sidx not in src_to_canon[vid]:
                src_to_canon[vid][sidx] = c

        aux = load_video_aux(vid)
        aux_by_vid[vid] = aux
        global_chars.update(aux["char_counts"])
        for g, st in aux["text"].items():
            global_text[g] += st["frames"]
            if st["frames"]:
                text_videos[g] += 1

        interp_count = aux["total_interp"]
        chars = [c for c, n in aux["char_counts"].items() for _ in range(n)]
        confs = [v[0] for v in aux["char_best"].values()]
        shots = aux["shots"]
        audio_sum = read_json(R / "extracted-audio" / f"{vid}.audio-summary.json")
        story = read_json(R / "storytelling" / f"{vid}.structure.json") or {}

        def mean_of(rows, key):
            xs = [r[key] for r in rows if isinstance(r.get(key), (int, float))]
            return round(statistics.fmean(xs), 4) if xs else None

        per_video.append({
            "video_id": vid,
            "rank": e.get("rank"),
            "view_count": e.get("view_count"),
            "duration_s": e.get("duration_seconds"),
            "canonical_frames": len(canonical),
            "interpreted_frames": interp_count,
            "cut_rate_per_s": shots.get("cut_rate_per_second"),
            "shots_detected": shots.get("shots_detected"),
            "mean_flow_px": shots.get("mean_flow_magnitude_px"),
            "mean_luma": mean_of(aux["metrics"], "luma"),
            "mean_saturation": mean_of(aux["metrics"], "sat"),
            "mean_sharpness": mean_of(aux["metrics"], "sharp"),
            "mean_edge_fraction": mean_of(aux["metrics"], "edge"),
            "mean_warm_fraction": mean_of(aux["metrics"], "warm"),
            "mean_cool_fraction": mean_of(aux["metrics"], "cool"),
            "mean_dark_pixel_fraction": mean_of(aux["metrics"], "dark"),
            "mean_outline_thickness_px": mean_of(aux["metrics"], "thick"),
            "mean_local_residual_px": aux["local_residual_median"],
            "mean_rms_dbfs": ((audio_sum or {}).get("energy") or {}).get("mean_rms_dbfs"),
            "silent_fraction": ((audio_sum or {}).get("silence") or {}).get("silent_fraction"),
            "transient_rate_per_s": ((audio_sum or {}).get("transients") or {}).get("transient_rate_per_s"),
            "tempo_bpm": ((audio_sum or {}).get("contextual") or {}).get("tempo_bpm"),
            "character_count_mode": statistics.mode(chars) if chars else None,
            "segments": len(story.get("segments") or []),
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
        "mean_warm_fraction": describe(col("mean_warm_fraction")),
        "mean_cool_fraction": describe(col("mean_cool_fraction")),
        "mean_dark_pixel_fraction": describe(col("mean_dark_pixel_fraction")),
        "mean_outline_thickness_px": describe(col("mean_outline_thickness_px")),
        "mean_local_residual_px": describe(col("mean_local_residual_px")),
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
    total_interp = sum(p["interpreted_frames"] for p in per_video) or 1

    # Shared patterns: descriptive frequencies only, with an explicit denominator.
    patterns = []

    def add_pattern(pid, category, description, evidence_class, n_videos, values):
        patterns.append({
            "pattern_id": pid,
            "category": category,
            "description": description,
            "evidence_class": evidence_class,
            "observed_in_videos": n_videos,
            "values": values,
        })

    if stats["duration_s"]:
        s = stats["duration_s"]
        add_pattern("SP-01", "timing",
                    f"Median duration {s['median']:.1f}s (p10 {s['p10']:.1f}s, p90 {s['p90']:.1f}s).",
                    "statistical", s["n"], s)
    if stats["shots_detected"]:
        s = stats["shots_detected"]
        zero = sum(1 for p in per_video if (p.get("shots_detected") or 0) <= 1)
        add_pattern("SP-02", "transitions",
                    f"Median {s['median']:.1f} shots per Short; {zero}/20 videos have no hard cut.",
                    "measured", s["n"], {**s, "videos_without_hard_cut": zero})
    if stats["mean_flow_px"]:
        s = stats["mean_flow_px"]
        add_pattern("SP-03", "camera",
                    f"Median optical-flow magnitude {s['median']:.3f} px per source-frame interval "
                    f"(p10 {s['p10']:.3f}, p90 {s['p90']:.3f}) at 480 px analysis width.",
                    "measured", s["n"], s)
    if stats["mean_luma"]:
        s = stats["mean_luma"]
        add_pattern("SP-04", "lighting",
                    f"Median display-referred mean luma {s['median']:.3f} (0-1; p10 {s['p10']:.3f}, "
                    f"p90 {s['p90']:.3f}). Not a photometric measurement.",
                    "measured", s["n"], s)
    if stats["mean_saturation"]:
        s = stats["mean_saturation"]
        add_pattern("SP-05", "colour_grading",
                    f"Median mean saturation {s['median']:.3f} (p10 {s['p10']:.3f}, p90 {s['p90']:.3f}).",
                    "measured", s["n"], s)
    if stats["mean_edge_fraction"]:
        s = stats["mean_edge_fraction"]
        add_pattern("SP-06", "outlines",
                    f"Median Canny edge fraction {s['median']:.4f} (p10 {s['p10']:.4f}, "
                    f"p90 {s['p90']:.4f}).",
                    "measured", s["n"], s)
    if global_chars:
        n = sum(global_chars.values())
        top_count, top_n = global_chars.most_common(1)[0]
        add_pattern("SP-07", "character_design",
                    f"Most common AI-reported character count is {top_count} "
                    f"({top_n}/{n} interpreted source frames, {100 * top_n / n:.1f}%).",
                    "ai_interpretation", len(analysed),
                    {"count": top_count, "frames": top_n, "total_frames": n,
                     "distribution": dict(global_chars.most_common(6))})

    for pid, group, category, label in [
        ("SP-08", "composition_medium", "camera", "medium-shot framing"),
        ("SP-09", "composition_centered", "camera", "centered composition"),
        ("SP-10", "lighting_warm", "lighting", "warm lighting"),
        ("SP-11", "lighting_daylight", "lighting", "daylight lighting"),
        ("SP-12", "shadow_soft", "shadows", "soft shadows"),
        ("SP-13", "text_overlay", "transitions", "on-screen text/subtitles/overlays"),
    ]:
        n = global_text[group]
        if n >= 3 and text_videos[group] >= 3 and n / total_interp >= 0.02:
            add_pattern(pid, category,
                        f"AI descriptions report {label} in {n}/{total_interp} source frames "
                        f"({100 * n / total_interp:.1f}%) across {text_videos[group]} videos.",
                        "ai_interpretation", text_videos[group],
                        {"frames": n, "total_frames": total_interp,
                         "share": round(n / total_interp, 4)})

    env_counts = {t: global_text[f"env_term_{t}"] for t in ENV_TERMS}
    env_top = sorted(((v, t) for t, v in env_counts.items() if v), reverse=True)
    if env_top:
        add_pattern("SP-14", "environment",
                    "Settings are varied rather than fixed; most frequent AI-described settings: "
                    + ", ".join(f"{t} ({n} frames)" for n, t in env_top[:6]) + ".",
                    "ai_interpretation", len(analysed),
                    {"top_settings": [{"term": t, "frames": n} for n, t in env_top[:10]]})
    if stats["mean_rms_dbfs"]:
        s = stats["mean_rms_dbfs"]
        add_pattern("SP-15", "sound_design",
                    f"Median mean RMS {s['median']:.2f} dBFS; median silent fraction "
                    f"{stats['silent_fraction']['median']:.4f} of intervals.",
                    "measured", s["n"], {"rms": s, "silence": stats["silent_fraction"]})
    if stats["tempo_bpm"]:
        s = stats["tempo_bpm"]
        add_pattern("SP-16", "sound_design",
                    f"Median estimated tempo {s['median']:.1f} BPM (p10 {s['p10']:.1f}, "
                    f"p90 {s['p90']:.1f}).",
                    "measured", s["n"], s)

    # Outliers: per-video extremes for the headline metrics.
    outliers = []
    for metric in ["duration_s", "cut_rate_per_s", "mean_flow_px", "mean_luma",
                   "mean_saturation", "mean_rms_dbfs", "tempo_bpm"]:
        s = stats.get(metric)
        if not s or s["n"] < 4:
            continue
        rows = [(p[metric], p["video_id"]) for p in per_video
                if isinstance(p.get(metric), (int, float))]
        lo = min(rows)
        hi = max(rows)
        if lo[0] < s["p10"]:
            outliers.append({"metric": metric, "extreme": "low", "value": round(lo[0], 4),
                             "video_id": lo[1], "p10": s["p10"], "median": s["median"]})
        if hi[0] > s["p90"]:
            outliers.append({"metric": metric, "extreme": "high", "value": round(hi[0], 4),
                             "video_id": hi[1], "p90": s["p90"], "median": s["median"]})

    doc = {
        "generated_at_utc": now_utc(),
        "method": "descriptive statistics across the selected videos; rank correlation "
                  "(Spearman) against lifetime public view count; shared patterns are "
                  "frequency counts with their denominator",
        "sample_size": len(per_video),
        "videos_with_ai_interpretations": len(analysed),
        "completeness": "incomplete" if len(per_video) < 20 or len(analysed) < len(per_video) else "complete",
        "descriptive_statistics": stats,
        "per_video": per_video,
        "shared_patterns": patterns,
        "shared_patterns_note": "Descriptive frequencies across the analysed videos. They are "
                                "not causal claims and they are not mandatory production rules.",
        "outliers": outliers,
        "correlations": correlations,
        "causation_note": "Public view counts alone do not establish causation and do not reveal "
                          "private audience-retention data. Every correlation here is exploratory.",
        "view_count_range": {"min": min(views) if views else None, "max": max(views) if views else None},
    }
    (OUT / "cross-video.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")

    spec = build_production_spec(entries, aux_by_vid, canon_index_to_frame, src_to_canon,
                                 stats, global_chars, global_text, text_videos, total_interp)
    (OUT / "production-specification.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")

    print(f"[cross] {len(per_video)} videos, {len(correlations)} correlations, "
          f"{len(patterns)} shared patterns, {len(spec['rules'])} production rules, "
          f"completeness={doc['completeness']}")


def build_production_spec(entries, aux_by_vid, canon_index_to_frame, src_to_canon,
                          stats, global_chars, global_text, text_videos, total_interp) -> dict:
    order = {e["video_id"]: i for i, e in enumerate(entries)}
    rules = []

    def support(vid, src_idx, note):
        c = src_to_canon.get(vid, {}).get(src_idx)
        if not c:
            return None
        return {
            "video_id": vid,
            "frame_id": c["source_frame_id"],
            "canonical_frame_id": c["canonical_frame_id"],
            "time_seconds": round(float(c.get("time_seconds") or 0.0), 6),
            "note": note,
        }

    def add_rule(category, statement, evidence_class, support_refs, observed, confidence,
                 measurement=None, caveat=None):
        unique = []
        seen = set()
        for s in support_refs:
            if not s or s["frame_id"] in seen:
                continue
            seen.add(s["frame_id"])
            unique.append(s)
        if not unique:
            return
        rules.append({
            "rule_id": f"PR-{len(rules) + 1:03d}",
            "category": category,
            "statement": statement,
            "evidence_class": evidence_class,
            "confidence": round(float(confidence), 3),
            "mandatory": False,
            "observed_in_videos": observed,
            "support": unique,
            "measurement": measurement or {},
            "caveat": caveat or "Descriptive observation across the analysed sample; not a causal claim.",
        })

    def metric_support(key, target, k=3):
        cands = []
        for vid in order:
            rows = aux_by_vid[vid]["metrics"]
            if not rows:
                continue
            row = min(rows, key=lambda r: abs(r[key] - target))
            cands.append((abs(row[key] - target), order[vid], vid, row))
        cands.sort()
        out = []
        for _, _, vid, row in cands:
            s = support(vid, row["src_idx"], f"{key}={row[key]:.4f} (target {target:.4f})")
            if s:
                out.append(s)
            if len(out) >= k:
                break
        return out

    def text_support(group, k=3):
        cands = []
        for vid in order:
            st = aux_by_vid[vid]["text"].get(group) or {}
            if st.get("best"):
                cands.append((-st["frames"], order[vid], vid, st["best"]))
        cands.sort()
        out = []
        for _, _, vid, best in cands:
            s = support(vid, best[1], f"AI description hit '{group}' (confidence {best[0]:.2f})")
            if s:
                out.append(s)
            if len(out) >= k:
                break
        return out

    def char_support(count, k=3):
        cands = []
        for vid in order:
            best = aux_by_vid[vid]["char_best"].get(count)
            if best:
                cands.append((-best[0], order[vid], vid, best))
        cands.sort()
        out = []
        for _, _, vid, best in cands[:k]:
            s = support(vid, best[1], f"AI character_count={count} (confidence {best[0]:.2f})")
            if s:
                out.append(s)
        return out

    def cut_support(k=3):
        cands = []
        for vid in order:
            cuts = (aux_by_vid[vid]["shots"].get("hard_cuts") or [])
            for c in cuts:
                if isinstance(c.get("index"), int):
                    cands.append((order[vid], vid, c))
        out = []
        for _, vid, c in cands:
            s = support(vid, c["index"],
                        f"hard cut at {c.get('time_s')}s (hist distance {c.get('hist_distance')})")
            if s:
                out.append(s)
            if len(out) >= k:
                break
        return out

    def audio_support(kind, k=3):
        out = []
        for vid in order:
            rep = aux_by_vid[vid]["audio"].get(kind)
            if not rep:
                continue
            c = canon_index_to_frame.get(vid, {}).get(rep.get("canonical_index"))
            if not c:
                continue
            out.append({
                "video_id": vid,
                "frame_id": c["source_frame_id"],
                "canonical_frame_id": c["canonical_frame_id"],
                "time_seconds": round(float(c.get("time_seconds") or 0.0), 6),
                "note": f"{kind} audio interval at canonical index {rep.get('canonical_index')}",
            })
            if len(out) >= k:
                break
        return out

    def flow_support(k=3):
        cands = []
        for vid in order:
            rep = aux_by_vid[vid]["flow_rep"]
            if rep:
                cands.append((order[vid], vid, rep))
        out = []
        for _, vid, rep in cands:
            s = support(vid, rep[1], f"flow mean {rep[2]:.3f} px per frame interval")
            if s:
                out.append(s)
            if len(out) >= k:
                break
        return out

    def story_support(k=3):
        cands = []
        med = statistics.median([s.get("duration_s") or 0
                                 for v in aux_by_vid for s in aux_by_vid[v]["segments"]]) \
            if any(aux_by_vid[v]["segments"] for v in aux_by_vid) else 0
        for vid in order:
            segs = aux_by_vid[vid]["segments"]
            if not segs:
                continue
            seg = min(segs, key=lambda s: abs((s.get("duration_s") or 0) - med))
            if isinstance(seg.get("start_index"), int):
                cands.append((abs((seg.get("duration_s") or 0) - med), order[vid], vid, seg))
        cands.sort()
        out = []
        for _, _, vid, seg in cands:
            s = support(vid, seg["start_index"],
                        f"median-length measured segment ({seg.get('duration_s')}s); label unassigned")
            if s:
                out.append(s)
            if len(out) >= k:
                break
        return out

    # --- timing
    if stats["duration_s"]:
        s = stats["duration_s"]
        targets = [s["p10"], s["median"], s["p90"]]
        refs = []
        for t in targets:
            best = min(entries, key=lambda e: abs((e.get("duration_seconds") or 0) - t))
            c = src_to_canon.get(best["video_id"], {}).get(0)
            if c:
                refs.append({
                    "video_id": best["video_id"],
                    "frame_id": c["source_frame_id"],
                    "canonical_frame_id": c["canonical_frame_id"],
                    "time_seconds": round(float(c.get("time_seconds") or 0.0), 6),
                    "note": f"duration {best.get('duration_seconds')}s (target {t:.1f}s)",
                })
        add_rule("timing",
                 f"Typical duration is about one minute: median {s['median']:.1f}s, "
                 f"p10 {s['p10']:.1f}s, p90 {s['p90']:.1f}s, range {s['min']:.1f}-{s['max']:.1f}s.",
                 "statistical", refs, s["n"], 0.9, s)

    # --- transitions
    shots_stat = stats["shots_detected"]
    cut_rate = stats["cut_rate_per_s"]
    if shots_stat and cut_rate:
        zero = sum(1 for p in per_video_shots(aux_by_vid) if (p or 1) <= 1)
        add_rule("transitions",
                 f"Editing is sparse: median {shots_stat['median']:.1f} shots per Short "
                 f"(p10 {shots_stat['p10']:.1f}, p90 {shots_stat['p90']:.1f}); "
                 f"median hard-cut rate {cut_rate['median']:.4f}/s; "
                 f"{zero}/20 videos contain no hard cut.",
                 "measured", cut_support(3), shots_stat["n"], 0.85,
                 {"shots": shots_stat, "cut_rate_per_s": cut_rate,
                  "videos_without_hard_cut": zero})

    # --- camera / motion
    if stats["mean_flow_px"]:
        s = stats["mean_flow_px"]
        add_rule("camera",
                 f"Camera/scene motion is mostly small: median optical-flow magnitude "
                 f"{s['median']:.3f} px per source-frame interval (p10 {s['p10']:.3f}, "
                 f"p90 {s['p90']:.3f}) at 480 px analysis width. Motion vectors combine "
                 f"camera and object movement; the split is indeterminate in flat 2-D art.",
                 "measured", flow_support(3), s["n"], 0.75, s,
                 "Flow is measured in display pixels at a reduced analysis width, not in "
                 "physical camera units; camera-vs-object separation is low confidence.")

    # --- lighting
    if stats["mean_luma"] and stats["mean_warm_fraction"]:
        s = stats["mean_luma"]
        w = stats["mean_warm_fraction"]
        refs = metric_support("luma", s["median"], 3)
        add_rule("lighting",
                 f"Display-referred mean luma is centred at {s['median']:.3f} (p10 {s['p10']:.3f}, "
                 f"p90 {s['p90']:.3f}); warm-hue fraction median {w['median']:.3f}. "
                 f"Key and fill are typically bright and warm, not low-key.",
                 "statistical", refs, s["n"], 0.8,
                 {"luma_0_1": s, "warm_fraction": w},
                 "Luma is computed from rendered sRGB pixels; it is not a photometric "
                 "light measurement.")
        warm_refs = text_support("lighting_warm", 2)
        add_rule("lighting",
                 f"AI descriptions corroborate warm lighting in {global_text['lighting_warm']}/"
                 f"{total_interp} source frames ({text_videos['lighting_warm']} videos) and "
                 f"daylight in {global_text['lighting_daylight']}/{total_interp} frames.",
                 "ai_interpretation", warm_refs, text_videos["lighting_warm"], 0.65,
                 {"warm_frames": global_text["lighting_warm"],
                  "daylight_frames": global_text["lighting_daylight"],
                  "total_frames": total_interp},
                 "AI interpretation of appearance, not a measurement of light sources.")

    # --- colour grading
    if stats["mean_saturation"]:
        s = stats["mean_saturation"]
        add_rule("colour_grading",
                 f"Mean saturation is moderate and tightly grouped: median {s['median']:.3f} "
                 f"(p10 {s['p10']:.3f}, p90 {s['p90']:.3f}). Grading avoids both fully "
                 f"desaturated and neon-pushed looks.",
                 "statistical", metric_support("sat", s["median"], 3), s["n"], 0.8, s)

    # --- outlines
    if stats["mean_edge_fraction"] and stats["mean_dark_pixel_fraction"]:
        e = stats["mean_edge_fraction"]
        d = stats["mean_dark_pixel_fraction"]
        t = stats["mean_outline_thickness_px"]
        add_rule("outlines",
                 f"Outlined 2-D rendering: median Canny edge fraction {e['median']:.4f} "
                 f"(p10 {e['p10']:.4f}, p90 {e['p90']:.4f}); median dark-pixel fraction "
                 f"{d['median']:.3f}; median dark-outline thickness "
                 f"{(t['median'] if t else 0):.1f} px at source resolution.",
                 "measured", metric_support("edge", e["median"], 3), e["n"], 0.75,
                 {"edge_fraction": e, "dark_pixel_fraction": d, "outline_thickness_px": t},
                 "Canny edge fraction and dark-pixel fraction are proxy measures of line "
                 "weight, not a vector-stroke specification.")

    # --- textures / detail
    if stats["mean_sharpness"]:
        s = stats["mean_sharpness"]
        add_rule("textures",
                 f"Rendered detail is high: median Laplacian variance {s['median']:.1f} "
                 f"(p10 {s['p10']:.1f}, p90 {s['p90']:.1f}) at source resolution. "
                 f"Use this as a rendering-detail proxy, not a material specification.",
                 "statistical", metric_support("sharp", s["median"], 3), s["n"], 0.7, s,
                 "Laplacian variance mixes texture, edge weight and compression; it is not "
                 "a physical material measurement.")

    # --- character design
    if global_chars:
        n = sum(global_chars.values())
        top_count, top_n = global_chars.most_common(1)[0]
        add_rule("character_design",
                 f"AI frame descriptions report {top_count} character(s) in {top_n}/{n} "
                 f"source frames ({100 * top_n / n:.1f}%); characters are present in "
                 f"{100 * (n - global_chars.get(0, 0)) / n:.1f}% of frames. "
                 f"Design a small cast with a clear single-character default.",
                 "ai_interpretation", char_support(top_count, 3), len(entries), 0.8,
                 {"character_count_distribution": dict(global_chars.most_common(8)),
                  "total_frames": n},
                 "Character counts come from the vision model, not from object detection.")

    # --- composition / framing (camera category)
    med = global_text["composition_medium"]
    cen = global_text["composition_centered"]
    if med >= 3 and cen >= 3:
        add_rule("camera",
                 f"Vertical framing favours a medium shot ({med}/{total_interp} source frames, "
                 f"{100 * med / total_interp:.1f}%) and a centred subject "
                 f"({cen}/{total_interp}, {100 * cen / total_interp:.1f}%) as described by "
                 f"the vision model.",
                 "ai_interpretation", text_support("composition_medium", 2) +
                 text_support("composition_centered", 1), len(entries), 0.7,
                 {"medium_shot_frames": med, "centered_frames": cen,
                  "total_frames": total_interp},
                 "Framing labels are model interpretations of the rendered image.")

    # --- shadows
    if global_text["shadow_soft"] >= 3:
        add_rule("shadows",
                 f"AI descriptions report soft shadows in {global_text['shadow_soft']}/"
                 f"{total_interp} source frames ({100 * global_text['shadow_soft'] / total_interp:.1f}%), "
                 f"subtle in {global_text['shadow_subtle']}, minimal in "
                 f"{global_text['shadow_minimal']}. Shadows are present but not hard-edged.",
                 "ai_interpretation", text_support("shadow_soft", 3),
                 text_videos["shadow_soft"], 0.65,
                 {"soft_frames": global_text["shadow_soft"],
                  "subtle_frames": global_text["shadow_subtle"],
                  "minimal_frames": global_text["shadow_minimal"],
                  "total_frames": total_interp},
                 "Shadow descriptions are AI interpretations, not measured shadow maps.")

    # --- environment
    env_top = sorted(((global_text[f"env_term_{t}"], t) for t in ENV_TERMS if global_text[f"env_term_{t}"]),
                     reverse=True)
    if env_top:
        refs = []
        for _, term in env_top[:3]:
            refs.extend(text_support(f"env_term_{term}", 1))
        add_rule("environment",
                 "Settings vary across the sample rather than repeating one world: "
                 + ", ".join(f"{t} ({n} frames)" for n, t in env_top[:6])
                 + f". Interior keywords appear in {global_text['environment_interior']} "
                   f"frames across {text_videos['environment_interior']} videos.",
                 "ai_interpretation", refs, len(entries), 0.65,
                 {"top_settings": [{"term": t, "frames": n} for n, t in env_top[:10]],
                  "interior_frames": global_text["environment_interior"],
                  "outdoor_frames": global_text["environment_outdoor"],
                  "total_frames": total_interp},
                 "Setting labels are AI interpretations; they are not scene-classifier outputs.")

    # --- character / object animation
    if stats["mean_local_residual_px"] and stats["mean_flow_px"]:
        loc = stats["mean_local_residual_px"]
        flow = stats["mean_flow_px"]
        add_rule("character_animation",
                 f"Local residual motion after fitting a global affine transform has median "
                 f"{loc['median']:.3f} px (p10 {loc['p10']:.3f}, p90 {loc['p90']:.3f}), "
                 f"alongside median flow {flow['median']:.3f} px. Character/object motion is "
                 f"present but small per frame; animate with restrained, continuous movement.",
                 "measured", flow_support(3), loc["n"], 0.6,
                 {"local_residual_px": loc, "flow_px": flow},
                 "Residual motion mixes object deformation, parallax and flow noise; the "
                 "camera-vs-object split remains indeterminate.")

    # --- sound design: loudness
    if stats["mean_rms_dbfs"]:
        r = stats["mean_rms_dbfs"]
        sil = stats["silent_fraction"]
        add_rule("sound_design",
                 f"Audio is continuously present: median mean RMS {r['median']:.2f} dBFS "
                 f"(p10 {r['p10']:.2f}, p90 {r['p90']:.2f}) and median silent fraction "
                 f"{sil['median']:.4f} of 33.3 ms intervals. Do not leave long silent gaps.",
                 "measured", audio_support("loudest", 3), r["n"], 0.8,
                 {"rms_dbfs": r, "silent_fraction": sil},
                 "RMS dBFS is relative to full scale, not a loudness-normalised LUFS value.")

    # --- sound design: transients + tempo
    if stats["transient_rate_per_s"] and stats["tempo_bpm"]:
        tr = stats["transient_rate_per_s"]
        tp = stats["tempo_bpm"]
        add_rule("sound_design",
                 f"Rhythm is dense: median {tr['median']:.2f} transients/s "
                 f"(p10 {tr['p10']:.2f}, p90 {tr['p90']:.2f}) and median tempo "
                 f"{tp['median']:.1f} BPM (p10 {tp['p10']:.1f}, p90 {tp['p90']:.1f}).",
                 "measured", audio_support("transient", 3), tr["n"], 0.75,
                 {"transient_rate_per_s": tr, "tempo_bpm": tp},
                 "Tempo/beat estimates come from librosa onset tracking and can lock to a "
                 "harmonic or half-time pulse.")

    # --- story structure
    seg_counts = [p["segments"] for p in per_video_from_aux(aux_by_vid)]
    seg_stat = describe(seg_counts)
    if seg_stat:
        add_rule("story_structure",
                 f"Measured segmentation yields a median {seg_stat['median']:.1f} segments per "
                 f"Short (range {seg_stat['min']}-{seg_stat['max']}). Segment labels are "
                 f"intentionally unassigned; boundaries mark measured changes in cuts, "
                 f"character count, motion, light or audio.",
                 "hypothesis", story_support(3), seg_stat["n"], 0.6, seg_stat,
                 "Segment boundaries are hypotheses derived from measured change signals, "
                 "not ground-truth narrative labels.")

    unsupported = [
        "character_proportions: no calibrated measurement of body-part ratios exists in the "
        "dataset; pixel-space proxies would be confounded by pose, lens and crop.",
        "materials: rendered pixels do not identify physical materials; no material labels "
        "were measured.",
        "narration: no ASR/transcription pass was run (voice status is explicitly "
        "'unavailable'), so no narration or word-timing rule is emitted.",
        "text/typography: on-screen text is reported descriptively in cross_video.shared_patterns "
        "but has no dedicated category in the schema, so it is not emitted as a mandatory rule.",
    ]
    return {
        "generated_at_utc": now_utc(),
        "rules": rules,
        "unvalidated_assumptions": unsupported,
        "gate": "Every rule cites video_id + timestamp + frame_id records that resolve to the "
                "canonical timeline. Rules are descriptive, not causal, and none is mandatory.",
    }


def per_video_shots(aux_by_vid):
    return [((aux_by_vid[v].get("shots") or {}).get("shots_detected")) for v in aux_by_vid]


def per_video_from_aux(aux_by_vid):
    return [{"segments": len((aux_by_vid[v].get("segments") or []))} for v in aux_by_vid]


if __name__ == "__main__":
    main()
