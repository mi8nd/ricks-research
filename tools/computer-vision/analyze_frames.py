#!/usr/bin/env python
"""Stage 6 - Per-source-frame computer vision metrics.

Every source frame gets exactly one JSONL record. Each metric group carries its own
`method`, `units` and `confidence`. If a group cannot be computed the group becomes
{"status":"unavailable","reason":...} but the record still exists - frames are never
silently skipped.

Deliberate wording choices:
  * "luma" (Y') is computed from sRGB-ENCODED values. It is *not* physical luminance.
  * "linear_luminance" is computed after sRGB de-gamma; still a display-referred value.
  * Colour temperature is an *apparent white-balance estimate* of rendered pixels, never
    a measurement of the scene illuminant.
  * Depth-of-field and foreground/background separation are proxies with low confidence
    on flat 2D art and are labelled as such.

Resumable: progress is tracked by source_frame_index in a checkpoint file; output is
append-only per video.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

os.environ.setdefault("OMP_NUM_THREADS", str(1))
os.environ.setdefault("OPENBLAS_NUM_THREADS", str(1))

import cv2
import numpy as np

cv2.setNumThreads(1)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SETTINGS = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
RESEARCH = PROJECT_ROOT / "research"
FRAMES = RESEARCH / "extracted-frames"
OUT = RESEARCH / "frame-metrics"

A = SETTINGS["analysis"]
BINS_RGB = A["color_histogram_bins"]
K = A["dominant_colors_k"]
CANNY_LO, CANNY_HI = 100, 200
DARK_LUMA_THRESHOLD = 0.25


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- colour helpers

def srgb_to_linear(x: np.ndarray) -> np.ndarray:
    x = x.astype(np.float32) / 255.0
    return np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4)


def luma_bt709_srgb_encoded(rgb_u8: np.ndarray) -> np.ndarray:
    """Y' from sRGB-encoded RGB using Rec.709 coefficients. Relative 0..1."""
    r = rgb_u8[..., 0].astype(np.float32) / 255.0
    g = rgb_u8[..., 1].astype(np.float32) / 255.0
    b = rgb_u8[..., 2].astype(np.float32) / 255.0
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def linear_luminance(rgb_u8: np.ndarray) -> np.ndarray:
    lin = srgb_to_linear(rgb_u8)
    return 0.2126 * lin[..., 0] + 0.7152 * lin[..., 1] + 0.0722 * lin[..., 2]


def mccamy_cct(rgb_u8: np.ndarray) -> dict:
    """Apparent correlated colour temperature from the mean chromaticity.

    McCamy's cubic approximation on CIE xy derived from linear sRGB. Valid only as a
    descriptive summary of the average colour cast of rendered pixels.
    """
    lin = srgb_to_linear(rgb_u8).reshape(-1, 3).mean(axis=0)
    r, g, b = lin
    X = 0.4124 * r + 0.3576 * g + 0.1805 * b
    Y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    Z = 0.0193 * r + 0.1192 * g + 0.9505 * b
    s = X + Y + Z
    if s <= 1e-9:
        return {"status": "unavailable", "reason": "degenerate chromaticity"}
    x, y = X / s, Y / s
    denom = 0.1858 * y - 0.2538
    if abs(denom) < 1e-6:
        return {"status": "unavailable", "reason": "McCamy denominator near zero"}
    n = (x - 0.3320) / denom
    cct = 449.0 * n ** 3 + 3525.0 * n ** 2 + 6823.3 * n + 5520.33
    return {
        "value_kelvin": round(float(cct), 1),
        "units": "kelvin",
        "method": "McCamy cubic approximation on CIE xy from mean linear sRGB",
        "confidence": 0.35,
        "interpretation": "apparent white-balance / colour cast of rendered pixels; NOT a scene illuminant measurement",
    }


def dominant_colors(rgb_u8: np.ndarray, k: int) -> dict:
    small = cv2.resize(rgb_u8, (96, 170), interpolation=cv2.INTER_AREA)
    data = small.reshape(-1, 3).astype(np.float32)
    # Cheap degeneracy guard on a 24x43 sample instead of a full row-sort unique().
    probe = cv2.resize(rgb_u8, (24, 43), interpolation=cv2.INTER_AREA).reshape(-1, 3)
    if len(np.unique(probe, axis=0)) < 2:
        return {"status": "unavailable", "reason": "frame is a single flat colour"}
    k = int(min(k, len(np.unique(probe, axis=0))))
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 20, 1.0)
    _, labels, centers = cv2.kmeans(data, k, None, criteria, 1, cv2.KMEANS_PP_CENTERS)
    counts = np.bincount(labels.flatten(), minlength=k).astype(np.float64)
    shares = counts / counts.sum()
    order = np.argsort(-shares)
    return {
        "colors": [
            {
                "rgb": [int(round(v)) for v in centers[i]],
                "hex": "#%02X%02X%02X" % tuple(int(round(v)) for v in centers[i]),
                "share": round(float(shares[i]), 4),
            }
            for i in order
        ],
        "k": int(k),
        "method": f"k-means (k={k}) on 96x170 INTER_AREA subsample, single k-means++ init",
        "units": "sRGB 0-255",
    }


def color_group(rgb: np.ndarray, hsv: np.ndarray, rgb_ds: np.ndarray, hsv_ds: np.ndarray) -> dict:
    """Distribution statistics use a 1-in-4 pixel sample (DS=2 per axis).

    Justification: with ~500k samples from a 2M-pixel frame, percentiles and histograms are
    stable to well under one grey level, while full-resolution passes are kept for the
    spatial metrics (edges, Laplacian, distance transform) where resolution matters.
    """
    flat_rgb = rgb.reshape(-1, 3)
    means = flat_rgb.mean(axis=0)

    flat_ds = rgb_ds.reshape(-1, 3)
    medians = np.median(flat_ds, axis=0)
    sat = hsv_ds[..., 1]
    hue = hsv_ds[..., 0].astype(np.int32) * 2  # OpenCV hue 0..179 -> degrees

    # One sort instead of six separate percentile/median calls on the same sample.
    sat_p = np.percentile(sat, [10, 25, 50, 75, 90])
    hue_median = float(np.median(hue))

    hist_rgb = [np.bincount(rgb_ds[..., c].ravel(), minlength=256) for c in range(3)]
    edges_r = np.linspace(0, 256, BINS_RGB + 1).astype(int)
    hist_rgb_binned = [
        np.add.reduceat(h, edges_r[:-1]).tolist() for h in hist_rgb
    ]
    hue_counts = np.bincount(hsv_ds[..., 0].ravel(), minlength=180)
    hue36 = hue_counts.reshape(36, 5).sum(axis=1).tolist()
    sat32 = np.bincount(np.clip(sat.ravel() // 8, 0, 31), minlength=32).tolist()
    val32 = np.bincount(np.clip(hsv_ds[..., 2].ravel() // 8, 0, 31), minlength=32).tolist()

    warm = float(((hue < 60) | (hue >= 300)).mean())
    cool = float(((hue >= 180) & (hue < 270)).mean())
    neutral = float(max(0.0, 1.0 - warm - cool))

    return {
        "mean_rgb": {
            "value": [round(float(v), 2) for v in means],
            "units": "sRGB 0-255",
            "method": "arithmetic mean over all pixels",
        },
        "median_rgb": {
            "value": [round(float(v), 2) for v in medians],
            "units": "sRGB 0-255",
            "method": "per-channel median over a 1-in-4 pixel sample",
        },
        "mean_rgb_normalised": [round(float(v) / 255.0, 4) for v in means],
        "hsv": {
            "mean_hue_deg": round(float(hue.mean()), 2),
            "median_hue_deg": round(hue_median, 2),
            "mean_saturation_0_1": round(float(sat.mean()) / 255.0, 4),
            "median_saturation_0_1": round(float(sat_p[2]) / 255.0, 4),
            "saturation_percentiles_0_1": {
                "p10": round(float(sat_p[0]) / 255.0, 4),
                "p25": round(float(sat_p[1]) / 255.0, 4),
                "p50": round(float(sat_p[2]) / 255.0, 4),
                "p75": round(float(sat_p[3]) / 255.0, 4),
                "p90": round(float(sat_p[4]) / 255.0, 4),
            },
            "mean_value_0_1": round(float(hsv_ds[..., 2].mean()) / 255.0, 4),
            "method": "OpenCV RGB->HSV (8-bit), hue scaled to degrees; distributions on a "
                      "1-in-4 pixel sample",
        },
        "dominant_colors": dominant_colors(rgb, K),        "histogram": {
            "rgb_bins": BINS_RGB,
            "rgb": hist_rgb_binned,
            "hue_bins_deg_10": 36,
            "hue": hue36,
            "saturation_bins_8": 32,
            "saturation": sat32,
            "value_bins_8": 32,
            "value": val32,
            "method": "per-channel count histograms on a 1-in-4 pixel sample",
        },
        "warm_cool": {
            "warm_fraction": round(warm, 4),
            "cool_fraction": round(cool, 4),
            "neutral_fraction": round(neutral, 4),
            "definition": "warm = hue 300-360 or 0-60 deg; cool = 180-270 deg; remainder neutral",
        },
        "apparent_colour_temperature": mccamy_cct(rgb_ds),
    }


def brightness_group(rgb_ds: np.ndarray, y_ds: np.ndarray) -> dict:
    """Brightness statistics on a 1-in-4 pixel sample (ds=2 per axis).

    Sampling justification: 518k samples from a 2M-pixel frame put percentile error far
    below one 8-bit level, and every number here is a distribution statistic, not a spatial
    one. The only full-resolution pass left in this tool is the edge/Laplacian work in
    `quality_group`, where resolution genuinely matters.
    """
    lin = linear_luminance(rgb_ds)
    lum255 = y_ds * 255.0
    yp = np.percentile(y_ds, [1, 5, 25, 50, 75, 95, 99])

    tiles = cv2.resize(lum255, (8, 8), interpolation=cv2.INTER_AREA)
    hist = np.bincount(np.clip((lum255.ravel() / 4.0).astype(np.int32), 0, 63),
                       minlength=64).tolist()

    return {
        "luma": {
            "mean_0_1": round(float(y_ds.mean()), 4),
            "median_0_1": round(float(yp[3]), 4),
            "std_0_1": round(float(y_ds.std()), 4),
            "percentiles_0_1": {
                "p05": round(float(yp[1]), 4),
                "p25": round(float(yp[2]), 4),
                "p50": round(float(yp[3]), 4),
                "p75": round(float(yp[4]), 4),
                "p95": round(float(yp[5]), 4),
            },
            "units": "relative 0-1 (display-referred)",
            "method": "Y' = 0.2126R+0.7152G+0.0722B on sRGB-encoded channels; "
                      "all statistics on a 1-in-4 pixel sample",
        },
        "linear_luminance": {
            "mean_0_1": round(float(lin.mean()), 4),
            "median_0_1": round(float(np.median(lin)), 4),
            "units": "relative 0-1 linear light equivalent",
            "method": "sRGB de-gamma then Rec.709 weights, on a 1-in-4 pixel sample",
            "note": "display-referred; not a photometric measurement of the original scene",
        },
        "histogram": {"bins": 64, "range": [0, 255], "counts": hist, "units": "luma 8-bit bins",
                      "method": "64-bin counts on a 1-in-4 pixel sample"},
        "highlights_p99_0_1": round(float(yp[6]), 4),
        "shadows_p01_0_1": round(float(yp[0]), 4),
        "clipping": {
            "high_clip_fraction": round(float((lum255 >= 250).mean()), 5),
            "low_clip_fraction": round(float((lum255 <= 5).mean()), 5),
            "definition": "fraction of sampled pixels at >=250 or <=5 of 255",
            "method": "computed on the same 1-in-4 pixel sample as the other statistics",
        },
        "local_brightness_tiles_8x8_0_1": [round(float(v) / 255.0, 3) for v in tiles.reshape(-1)],
        "contrast": {
            "std_0_1": round(float(y_ds.std()), 4),
            "p95_minus_p05_0_1": round(float(yp[5] - yp[1]), 4),
            "method": "std-dev of Y' and 5-95 percentile spread on a 1-in-4 pixel sample",
        },
    }


def quality_group(gray: np.ndarray, edges: np.ndarray) -> dict:
    lap = cv2.Laplacian(gray, cv2.CV_64F, ksize=3)
    sharpness = float(lap.var())

    edge_fraction = float((edges > 0).mean())

    # texture: std-dev of local tiles on a downsample (64x114 -> 32x19 tiles of 2x6 px)
    small = cv2.resize(gray, (64, 114), interpolation=cv2.INTER_AREA)
    tiles = small.reshape(19, 6, 32, 2).std(axis=(1, 3))

    # noise: residual after median blur
    med = cv2.medianBlur(gray, 3)
    noise_sigma = float((gray.astype(np.float32) - med.astype(np.float32)).std())

    # fg/bg separability via Otsu between-class variance ratio
    hist = cv2.calcHist([gray], [0], None, [256], [0, 256]).ravel()
    total = hist.sum()
    omega = np.cumsum(hist) / total
    mu = np.cumsum(hist * np.arange(256)) / total
    mu_t = mu[-1]
    with np.errstate(divide="ignore", invalid="ignore"):
        sigma_b = (mu_t * omega - mu) ** 2 / (omega * (1 - omega))
    sigma_b = np.nan_to_num(sigma_b, nan=0.0, posinf=0.0)
    best = int(np.argmax(sigma_b))
    total_var = float(((np.arange(256) - mu_t) ** 2 * hist).sum() / total)
    separability = float(sigma_b[best] / total_var) if total_var > 1e-9 else 0.0

    fg_fraction = float((gray > best).mean())

    # depth-of-field proxy: centre sharpness vs border sharpness
    h, w = gray.shape
    cy0, cy1 = int(h * 0.3), int(h * 0.7)
    cx0, cx1 = int(w * 0.3), int(w * 0.7)
    center_sharp = float(lap[cy0:cy1, cx0:cx1].var())
    center_area_share = ((cy1 - cy0) * (cx1 - cx0)) / float(h * w)
    border_sharp = max(sharpness - center_sharp * center_area_share, 1e-9)

    return {
        "sharpness": {
            "laplacian_variance": round(sharpness, 2),
            "units": "variance of Laplacian response (8-bit grey, ksize=3)",
            "method": "cv2.Laplacian(gray, CV_64F, ksize=3).var()",
        },
        "blur": {
            "relative_blur_index": round(1.0 / (1.0 + math.log1p(sharpness)), 5),
            "units": "unitless, 0 = sharpest possible, 1 = fully blurred",
            "method": "monotonic transform of Laplacian variance; comparative only",
            "confidence": 0.6,
        },
        "edges": {
            "canny_edge_fraction": round(edge_fraction, 5),
            "thresholds": [CANNY_LO, CANNY_HI],
            "units": "fraction of pixels flagged as edge",
            "method": "cv2.Canny(100,200) on 8-bit grey",
        },
        "texture": {
            "tile_std_mean": round(float(tiles.mean()), 3),
            "tile_std_spread": round(float(tiles.std()), 3),
            "units": "8-bit grey levels",
            "method": "std-dev within 2x6-pixel tiles of a 64x114 downsample (19x32 tiles)",
        },
        "noise": {
            "highpass_sigma": round(noise_sigma, 3),
            "units": "8-bit grey levels",
            "method": "std-dev of (gray - medianBlur3x3)",
        },
        "foreground_background": {
            "otsu_threshold": best,
            "separability": round(separability, 4),
            "foreground_fraction": round(fg_fraction, 4),
            "units": "unitless / fraction",
            "method": "Otsu between-class variance ratio on grey histogram",
            "confidence": 0.5,
            "caveat": "proxy only; flat 2D art has no true depth cue",
        },
        "depth_of_field": {
            "centre_to_border_sharpness_ratio": round(center_sharp / border_sharp, 3),
            "confidence": 0.2,
            "caveat": "not a real depth measurement; flat animation has no physical focus plane",
        },
    }


def outline_group(gray: np.ndarray, edges: np.ndarray) -> dict:
    dark = (gray.astype(np.float32) / 255.0) < DARK_LUMA_THRESHOLD
    dark_frac = float(dark.mean())

    # distance transform inside the dark mask -> thickness proxy
    dist = cv2.distanceTransform(dark.astype(np.uint8), cv2.DIST_L2, 3)
    thick_vals = dist[dist > 0]
    if thick_vals.size:
        thickness = {
            "mean_px": round(float(thick_vals.mean()), 3),
            "p90_px": round(float(np.percentile(thick_vals, 90)), 3),
            "max_px": round(float(thick_vals.max()), 3),
        }
    else:
        thickness = {"status": "unavailable", "reason": "no dark pixels"}

    n, labels, stats, _ = cv2.connectedComponentsWithStats((edges > 0).astype(np.uint8), connectivity=8)
    if n > 1:
        areas = stats[1:, cv2.CC_STAT_AREA]
        continuity = {
            "component_count": int(n - 1),
            "mean_component_px": round(float(areas.mean()), 2),
            "median_component_px": round(float(np.median(areas)), 2),
            "largest_component_px": int(areas.max()),
            "components_over_200px": int((areas > 200).sum()),
            "units": "pixels",
            "method": "8-connected components of the Canny edge map",
        }
    else:
        continuity = {"status": "unavailable", "reason": "no edge components"}

    dark_near_edge = cv2.dilate((edges > 0).astype(np.uint8), np.ones((3, 3), np.uint8))
    return {
        "dark_pixel_fraction": {
            "value": round(dark_frac, 5),
            "units": "fraction of pixels with luma < 0.25",
            "method": "threshold on Y' (sRGB-encoded Rec.709)",
        },
        "outline_thickness": thickness,
        "edge_continuity": continuity,
        "edge_density": {
            "value": round(float((edges > 0).mean()), 5),
            "units": "fraction of edge pixels",
            "method": "Canny(100,200)",
        },
        "object_boundary_visibility": {
            "dark_on_edge_fraction": round(float(((dark & (dark_near_edge > 0))).sum() / max(dark.sum(), 1)), 4),
            "units": "fraction of dark pixels adjacent to an edge",
            "method": "dark mask intersected with a 3x3 dilation of the edge map",
            "confidence": 0.55,
        },
    }


def region_group(rgb: np.ndarray, prev_small: np.ndarray | None, prev_hist: np.ndarray | None) -> tuple[dict, np.ndarray, np.ndarray]:
    small = cv2.resize(rgb, (54, 96), interpolation=cv2.INTER_AREA)
    data = small.reshape(-1, 3).astype(np.float32)
    k = 4
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 12, 1.0)
    _, labels, centers = cv2.kmeans(data, k, None, criteria, 1, cv2.KMEANS_PP_CENTERS)
    shares = np.bincount(labels.flatten(), minlength=k) / labels.size

    lab = cv2.cvtColor(small, cv2.COLOR_RGB2LAB)
    hist = cv2.calcHist([lab], [0, 1], None, [16, 16], [0, 256, 0, 256])
    cv2.normalize(hist, hist)

    out = {
        "region_count": k,
        "largest_region_share": round(float(shares.max()), 4),
        "region_shares": [round(float(v), 4) for v in np.sort(shares)[::-1]],
        "method": "k-means (k=4) on 54x96 INTER_AREA subsample; shares are area fractions",
    }
    if prev_small is not None:
        diff = np.abs(small.astype(np.int16) - prev_small.astype(np.int16))
        out["frame_delta"] = {
            "mean_abs_rgb_diff": round(float(diff.mean()) / 255.0, 5),
            "units": "relative 0-1",
            "method": "mean absolute per-channel difference on the 54x96 subsample",
        }
        out["mean_abs_rgb_diff"] = out["frame_delta"]["mean_abs_rgb_diff"]
        if prev_hist is not None:
            d = cv2.compareHist(prev_hist, hist, cv2.HISTCMP_BHATTACHARYYA)
            out["lab_hist_bhattacharyya"] = round(float(d), 5)
    return out, small, hist


def frame_context(path: Path) -> tuple[np.ndarray, np.ndarray]:
    """Cheap previous-frame context used for frame-delta features only."""
    img = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError(f"unreadable image: {path}")
    small = cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2RGB), (54, 96),
                       interpolation=cv2.INTER_AREA)
    lab = cv2.cvtColor(small, cv2.COLOR_RGB2LAB)
    hist = cv2.calcHist([lab], [0, 1], None, [16, 16], [0, 256, 0, 256])
    cv2.normalize(hist, hist)
    return small, hist


def analyze_frame(path: Path, prev_small, prev_hist) -> tuple[dict, np.ndarray, np.ndarray]:
    img = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError(f"unreadable image: {path}")
    rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    edges = cv2.Canny(gray, CANNY_LO, CANNY_HI)
    rgb_ds = rgb[::2, ::2]
    hsv_ds = hsv[::2, ::2]
    y_ds = luma_bt709_srgb_encoded(rgb_ds)

    rec: dict = {}
    groups = {
        "color": lambda: color_group(rgb, hsv, rgb_ds, hsv_ds),
        "brightness": lambda: brightness_group(rgb_ds, y_ds),
        "quality": lambda: quality_group(gray, edges),
        "outlines": lambda: outline_group(gray, edges),
    }
    for name, fn in groups.items():
        try:
            rec[name] = fn()
        except Exception as exc:  # keep the record, never drop the frame
            rec[name] = {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}"}

    try:
        regions, small, hist = region_group(rgb, prev_small, prev_hist)
        rec["scene"] = regions
    except Exception as exc:
        rec["scene"] = {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}"}
        small = prev_small
        hist = prev_hist

    return rec, (small if small is not None else prev_small), (hist if hist is not None else prev_hist)


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage 6 per-frame CV metrics")
    ap.add_argument("--video", required=True)
    ap.add_argument("--limit", type=int, default=0, help="stop after N frames (0 = all)")
    ap.add_argument("--restart", action="store_true", help="discard prior output for this video")
    args = ap.parse_args()

    vid = args.video
    fdir = FRAMES / vid
    manifest = fdir / "frames.manifest.jsonl"
    if not manifest.exists():
        raise SystemExit(f"missing manifest: {manifest}")

    OUT.mkdir(parents=True, exist_ok=True)
    out_path = OUT / f"{vid}.metrics.jsonl"
    ckpt_path = OUT / f"{vid}.checkpoint.json"

    entries = []
    with manifest.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                entries.append(json.loads(line))
    total = len(entries)
    if args.limit:
        entries = entries[: args.limit]

    # Resume by frame ID rather than by line count: a crash mid-batch then can never
    # duplicate a record, and a resumed run still recomputes the previous-frame context so
    # `frame_delta` stays correct across the seam.
    done: set[str] = set()
    if out_path.exists() and not args.restart:
        with out_path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    done.add(json.loads(line)["source_frame_id"])
                except (json.JSONDecodeError, KeyError):
                    continue
        if done:
            print(f"[cv] {vid}: {len(done)} frames already analysed, skipping those")

    prev_small, prev_hist = None, None
    # `done` is a prefix in every normal run; rebuild the one frame of context in O(1)
    # instead of re-analysing every already-finished frame.
    start = len(entries)
    for i, e in enumerate(entries):
        if e["source_frame_id"] not in done:
            start = i
            break
    if 0 < start < len(entries):
        try:
            prev_small, prev_hist = frame_context(fdir / entries[start - 1]["file"])
        except Exception:
            prev_small, prev_hist = None, None
    if done:
        print(f"[cv] {vid}: resuming at frame {start}/{len(entries)}")

    written = 0
    todo = 0
    flush_every = SETTINGS["resources"]["jsonl_flush_every"]
    t0 = __import__("time").time()
    with out_path.open("a" if done else "w", encoding="utf-8") as fh:
        for i in range(start, len(entries)):
            e = entries[i]
            path = fdir / e["file"]
            rec, prev_small, prev_hist = analyze_frame(path, prev_small, prev_hist)
            record = {
                "source_frame_id": e["source_frame_id"],
                "source_frame_index": e["source_frame_index"],
                "pts_time": e.get("pts_time"),
                "width": e.get("width"),
                "height": e.get("height"),
                "source": "measured",
                "analyzer": "tools/computer-vision/analyze_frames.py",
                "analyzer_version": "1.0.0",
                "analyzed_at_utc": now_utc(),
                **rec,
            }
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")
            written += 1
            todo += 1
            if written % flush_every == 0:
                fh.flush()
                os.fsync(fh.fileno())
                ckpt_path.write_text(json.dumps({
                    "video_id": vid,
                    "next_index": i + 1,
                    "total": total,
                    "updated_at_utc": now_utc(),
                }, indent=2), encoding="utf-8")
                rate = todo / max(__import__("time").time() - t0, 1e-6)
                print(f"  [{vid}] {i+1}/{len(entries)} frames ({rate:.2f} fps)")
        fh.flush()
        os.fsync(fh.fileno())

    ckpt_path.write_text(json.dumps({
        "video_id": vid,
        "next_index": len(entries),
        "total": total,
        "complete": len(entries) == total,
        "updated_at_utc": now_utc(),
    }, indent=2), encoding="utf-8")
    print(f"[cv] {vid}: wrote {todo} new frames ({len(done)} pre-existing) in "
          f"{__import__('time').time()-t0:.0f}s -> {out_path.name}")


if __name__ == "__main__":
    sys.exit(main())
