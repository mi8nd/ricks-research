#!/usr/bin/env python
"""Stage 9 - Camera and motion analysis on every consecutive source-frame pair.

For each pair (S[i], S[i+1]) this writes a record with:
  * dense optical flow summary (Farneback) - magnitude/direction statistics
  * phase correlation - global translation with its confidence peak
  * robust global-motion fit (partial affine, RANSAC) - translation, zoom, rotation,
    inlier ratio and residual error
  * residual (local/object) motion after removing the global fit
  * cut / transition evidence, reported as separate signals plus a combined verdict

Camera-vs-object separation is deliberately conservative. In flat 2D animation a
whole-frame translation is produced identically by "camera pans" and "art slides", so the
record says `indeterminate` instead of guessing.

Written:
  research/motion-analysis/<id>.pairs.jsonl
  research/motion-analysis/<id>.shots.json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

os.environ.setdefault("OMP_NUM_THREADS", "1")

import cv2
import numpy as np

cv2.setNumThreads(1)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SETTINGS = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
FRAMES = PROJECT_ROOT / "research" / "extracted-frames"
OUT = PROJECT_ROOT / "research" / "motion-analysis"
A = SETTINGS["analysis"]
FLOW_W = 480
CUT_HIST_THRESHOLD = A["scene_cut_threshold"]


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_gray(path: Path, width: int = FLOW_W):
    img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise RuntimeError(f"unreadable: {path}")
    h = int(round(img.shape[0] * width / img.shape[1]))
    return cv2.resize(img, (width, h), interpolation=cv2.INTER_AREA)


def hsv_hist(rgb_small: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(rgb_small, cv2.COLOR_RGB2HSV)
    h = cv2.calcHist([hsv], [0, 1], None, [32, 32], [0, 180, 0, 256])
    cv2.normalize(h, h)
    return h


def pair_analysis(prev_gray, curr_gray, prev_hist, curr_hist) -> dict:
    flow = cv2.calcOpticalFlowFarneback(
        prev_gray, curr_gray, None,
        A["flow_pyr_scale"], A["flow_levels"], A["flow_winsize"], 3, 5, 1.2, 0,
    )
    mag, ang = cv2.cartToPolar(flow[..., 0], flow[..., 1], angleInDegrees=True)

    # robust global fit on a grid of source points
    h, w = prev_gray.shape
    ys, xs = np.mgrid[8:h - 8:12, 8:w - 8:12]
    src = np.stack([xs.ravel(), ys.ravel()], axis=1).astype(np.float32)
    dst = src + flow[ys.ravel(), xs.ravel()]
    M, inliers = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC,
                                             ransacReprojThreshold=1.5, maxIters=1500, confidence=0.995)
    global_fit: dict
    if M is None:
        global_fit = {"status": "unavailable", "reason": "affine fit failed"}
        tx = ty = scale = rot = None
        inlier_ratio = 0.0
        residual_err = None
        local_mag_mean = float(mag.mean())
    else:
        tx, ty = float(M[0, 2]), float(M[1, 2])
        scale = float(math.hypot(M[0, 0], M[1, 0]))
        rot = float(math.degrees(math.atan2(M[1, 0], M[0, 0])))
        inlier_ratio = float(inliers.mean()) if inliers is not None else 0.0
        pred = (src @ M[:, :2].T) + M[:, 2]
        residual_err = float(np.linalg.norm(pred - dst, axis=1).mean())
        global_fit = {
            "translation_px": [round(tx, 3), round(ty, 3)],
            "translation_norm_px": round(float(math.hypot(tx, ty)), 3),
            "scale": round(scale, 5),
            "zoom_percent": round((scale - 1.0) * 100.0, 3),
            "rotation_deg": round(rot, 3),
            "inlier_ratio": round(inlier_ratio, 4),
            "mean_residual_px": round(residual_err, 3),
            "method": "cv2.estimateAffinePartial2D + RANSAC on a 12 px grid of flow vectors",
            "confidence": round(min(1.0, inlier_ratio), 3),
        }
        # residual motion field
        affine_disp = (src @ M[:, :2].T) + M[:, 2] - src
        local_mag_mean = float(np.linalg.norm(dst - src - affine_disp, axis=1).mean())

    # phase correlation (global translation, subpixel)
    try:
        px, py = cv2.phaseCorrelate(prev_gray.astype(np.float32), curr_gray.astype(np.float32))
        pc_mag = float(math.hypot(px, py))
        pc = {"shift_px": [round(px, 3), round(py, 3)], "shift_norm_px": round(pc_mag, 3)}
    except Exception as exc:
        pc = {"status": "unavailable", "reason": str(exc)}

    hist_dist = float(cv2.compareHist(prev_hist, curr_hist, cv2.HISTCMP_BHATTACHARYYA)) if prev_hist is not None else None

    # ---- cut / transition evidence (each signal recorded separately)
    signals = {
        "histogram_distance": hist_dist,
        "histogram_exceeded": bool(hist_dist is not None and hist_dist > CUT_HIST_THRESHOLD),
        "global_fit_failed": M is None,
        "low_inlier_ratio": bool(M is not None and inlier_ratio < 0.35),
        "large_flow_mean_px": bool(float(mag.mean()) > 12.0),
    }
    agree = sum([signals["histogram_exceeded"], signals["global_fit_failed"],
                 signals["low_inlier_ratio"], signals["large_flow_mean_px"]])
    is_cut = agree >= 2 and signals["histogram_exceeded"]

    # ---- camera vs scene verdict
    if float(mag.mean()) < 0.15:
        verdict, why = "static", "mean flow magnitude below 0.15 px"
    elif inlier_ratio > 0.75 and local_mag_mean < 0.6 * max(float(mag.mean()), 1e-9):
        verdict = "global_coherent"
        why = ("flow is coherent across the frame; separable into a global transform, but the "
               "physical cause (camera move vs art translation) is NOT determinable in flat 2D art")
    elif local_mag_mean >= 0.6 * max(float(mag.mean()), 1e-9):
        verdict = "local_motion_dominant"
        why = "residual motion after the global fit is a large share of total motion"
    else:
        verdict = "mixed"
        why = "global and local motion are comparable"

    return {
        "flow": {
            "mean_magnitude_px": round(float(mag.mean()), 3),
            "median_magnitude_px": round(float(np.median(mag)), 3),
            "p95_magnitude_px": round(float(np.percentile(mag, 95)), 3),
            "dominant_direction_deg": round(float(np.median(ang)), 2),
            "direction_dispersion_deg": round(float(np.std(ang)), 2),
            "method": f"Farneback (pyr_scale={A['flow_pyr_scale']}, levels={A['flow_levels']}, "
                      f"winsize={A['flow_winsize']}) on {FLOW_W}px-wide grey frames",
            "units": "pixels per source-frame interval",
        },
        "phase_correlation": pc,
        "global_motion": global_fit,
        "local_motion": {
            "mean_residual_px": round(local_mag_mean, 4),
            "definition": "mean magnitude of (flow - fitted affine displacement)",
        },
        "apparent_acceleration": None,  # filled by the shot-level pass
        "cut_evidence": {
            "signals": signals,
            "agreeing_signals": agree,
            "is_hard_cut": bool(is_cut),
            "threshold_histogram": CUT_HIST_THRESHOLD,
            "rule": "requires histogram distance > threshold AND >= 2 agreeing signals",
        },
        "camera_vs_scene": {
            "verdict": verdict,
            "uncertainty_reason": why,
            "confidence": 0.3 if verdict == "global_coherent" else 0.55,
        },
    }


def summarize_pairs(out_path: Path) -> tuple[list[dict], list[float]]:
    """Rebuild cut list and flow magnitudes from the complete pairs file.

    The in-memory accumulators only cover the current attempt. Reading the file
    makes the summary correct after a resume or when the checkpoint says the
    pairs are already complete.
    """
    cuts: list[dict] = []
    mags: list[float] = []
    if not out_path.exists():
        return cuts, mags
    with out_path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("status") == "failed":
                continue
            m = (rec.get("flow") or {}).get("mean_magnitude_px")
            if isinstance(m, (int, float)):
                mags.append(m)
            ce = rec.get("cut_evidence") or {}
            if ce.get("is_hard_cut"):
                cuts.append({
                    "index": rec.get("to_index"),
                    "time_s": rec.get("time_end_s"),
                    "hist_distance": (ce.get("signals") or {}).get("histogram_distance"),
                })
    cuts.sort(key=lambda c: c["index"] if c["index"] is not None else -1)
    return cuts, mags


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage 9 motion analysis")
    ap.add_argument("--video", required=True)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--end", type=int, default=0)
    args = ap.parse_args()

    vid = args.video
    fdir = FRAMES / vid
    manifest = fdir / "frames.manifest.jsonl"
    if not manifest.exists():
        raise SystemExit(f"missing manifest: {manifest}")

    entries = [json.loads(l) for l in manifest.read_text(encoding="utf-8").splitlines() if l.strip()]
    if args.end:
        entries = entries[: args.end]
    if args.start:
        entries = entries[args.start:]

    OUT.mkdir(parents=True, exist_ok=True)
    out_path = OUT / f"{vid}.pairs.jsonl"
    ckpt = OUT / f"{vid}.pairs.checkpoint.json"
    start_i = 0
    if ckpt.exists():
        start_i = json.loads(ckpt.read_text(encoding="utf-8")).get("next_pair", 0)
        print(f"[motion] {vid}: resuming at pair {start_i}")

    prev_gray = None
    prev_hist = None
    if start_i > 0:
        p = fdir / entries[max(start_i - 1, 0)]["file"]
        prev_gray = load_gray(p)
        img = cv2.imread(str(p), cv2.IMREAD_COLOR)
        prev_hist = hsv_hist(cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2RGB), (96, 170)))

    mode = "a" if start_i > 0 else "w"
    with out_path.open(mode, encoding="utf-8") as fh:
        for i in range(max(start_i, 1), len(entries)):
            prev_e, curr_e = entries[i - 1], entries[i]
            try:
                if prev_gray is None:
                    prev_gray = load_gray(fdir / prev_e["file"])
                    pimg = cv2.imread(str(fdir / prev_e["file"]), cv2.IMREAD_COLOR)
                    prev_hist = hsv_hist(cv2.resize(cv2.cvtColor(pimg, cv2.COLOR_BGR2RGB), (96, 170)))
                curr_gray = load_gray(fdir / curr_e["file"])
                cimg = cv2.imread(str(fdir / curr_e["file"]), cv2.IMREAD_COLOR)
                curr_hist = hsv_hist(cv2.resize(cv2.cvtColor(cimg, cv2.COLOR_BGR2RGB), (96, 170)))

                res = pair_analysis(prev_gray, curr_gray, prev_hist, curr_hist)
                rec = {
                    "pair_id": f"{vid}_S{prev_e['source_frame_index']:06d}__S{curr_e['source_frame_index']:06d}",
                    "from_source_frame_id": prev_e["source_frame_id"],
                    "to_source_frame_id": curr_e["source_frame_id"],
                    "from_index": prev_e["source_frame_index"],
                    "to_index": curr_e["source_frame_index"],
                    "time_start_s": prev_e.get("pts_time"),
                    "time_end_s": curr_e.get("pts_time"),
                    "delta_t_s": (round(curr_e["pts_time"] - prev_e["pts_time"], 6)
                                  if prev_e.get("pts_time") is not None and curr_e.get("pts_time") is not None else None),
                    "source": "measured",
                    "analyzer": "tools/motion-analysis/analyze_motion.py",
                    "analyzed_at_utc": now_utc(),
                    **res,
                }
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
                prev_gray, prev_hist = curr_gray, curr_hist
            except Exception as exc:
                fh.write(json.dumps({
                    "pair_id": f"{vid}_S{prev_e['source_frame_index']:06d}__S{curr_e['source_frame_index']:06d}",
                    "from_source_frame_id": prev_e["source_frame_id"],
                    "to_source_frame_id": curr_e["source_frame_id"],
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }) + "\n")
                prev_gray = prev_hist = None

            if i % 200 == 0:
                fh.flush()
                ckpt.write_text(json.dumps({"next_pair": i, "updated_at_utc": now_utc()}), encoding="utf-8")
                print(f"  [{vid}] pair {i}/{len(entries)-1}")

    ckpt.write_text(json.dumps({"next_pair": len(entries), "complete": True,
                                "updated_at_utc": now_utc()}), encoding="utf-8")

    # Rebuild the summary from the complete pairs file. The in-memory lists above
    # only contain this attempt's records, so a resumed or already-complete run
    # would otherwise publish an empty summary (0 cuts, no flow).
    cuts, mags = summarize_pairs(out_path)

    # shot list from the cut indices. `inbound` describes how the shot starts,
    # so the first shot starts the file and each later shot starts on a hard cut.
    shots = []
    starts = [(0, "start_of_file")] + [(c["index"], "hard_cut") for c in cuts]
    for j, (start, inbound) in enumerate(starts):
        end = cuts[j]["index"] - 1 if j < len(cuts) else len(entries) - 1
        if start is None or end < start:
            continue
        shots.append({
            "start_index": start,
            "end_index": end,
            "start_time_s": entries[start].get("pts_time"),
            "end_time_s": entries[end].get("pts_time"),
            "inbound": inbound,
        })
    shot_doc = {
        "video_id": vid,
        "generated_at_utc": now_utc(),
        "source_frame_count": len(entries),
        "shots_detected": len(shots),
        "hard_cuts": cuts,
        "mean_flow_magnitude_px": round(float(np.mean(mags)), 4) if mags else None,
        "median_flow_magnitude_px": round(float(np.median(mags)), 4) if mags else None,
        "shots": shots,
        "cut_rate_per_second": round(len(cuts) / max(entries[-1].get("pts_time") or 1, 1e-9), 3),
        "method_note": "shots are delimited by frames whose pair evidence passed the hard-cut rule; "
                       "dissolves and fades are reported per-pair, not as cuts",
    }
    (OUT / f"{vid}.shots.json").write_text(json.dumps(shot_doc, indent=2), encoding="utf-8")
    print(f"[motion] {vid}: {len(entries)-1} pairs, {len(cuts)} hard cuts, {len(shots)} shots")


if __name__ == "__main__":
    sys.exit(main())
