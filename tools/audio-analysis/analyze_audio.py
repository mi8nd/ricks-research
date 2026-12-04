#!/usr/bin/env python
"""Stage 8b - Audio analysis on the canonical 30 FPS grid.

One record per canonical interval [n/30, (n+1)/30). Features are computed from the
exact sample range belonging to each interval (zero-padded only if the file ends
mid-interval, which is recorded). Contextual features (tempo/beats/onsets) use an
overlapping STFT and are reported separately so the per-interval grid stays honest.

Written:
  research/extracted-audio/<id>.intervals.jsonl
  research/extracted-audio/<id>.audio-summary.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import soundfile as sf

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SETTINGS = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
AUDIO = PROJECT_ROOT / "research" / "extracted-audio"
FPS = SETTINGS["canonical_timeline"]["fps"]
SILENCE_DBFS = 20.0 * math.log10(max(SETTINGS["analysis"]["silence_rms_threshold"], 1e-9))

BANDS = [
    ("sub_20_125", 20, 125),
    ("bass_125_250", 125, 250),
    ("lowmid_250_500", 250, 500),
    ("mid_500_1000", 500, 1000),
    ("himid_1000_2000", 1000, 2000),
    ("presence_2000_4000", 2000, 4000),
    ("brilliance_4000_8000", 4000, 8000),
    ("air_8000_16000", 8000, 16000),
]


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def dbfs(x: float) -> float:
    return round(20.0 * math.log10(max(x, 1e-9)), 3)


def band_fractions(freqs: np.ndarray, power: np.ndarray) -> dict:
    total = float(power.sum())
    if total <= 0:
        return {"status": "unavailable", "reason": "zero spectral power"}
    out = {}
    for name, lo, hi in BANDS:
        mask = (freqs >= lo) & (freqs < hi)
        out[name] = round(float(power[mask].sum()) / total, 4)
    return out


def analyse(vid: str) -> dict:
    path = AUDIO / f"{vid}.flac"
    if not path.exists():
        return {"status": "unavailable", "reason": f"missing {path.name}"}

    # Idempotent: never rewrite an analysis that is already complete and covers every
    # canonical interval. This keeps verified research data intact when the pipeline is
    # resumed with `run_all -From interpret` (which re-enters this stage after the AI
    # stage finishes). Delete the two files to force a recompute.
    done_summary = AUDIO / f"{vid}.audio-summary.json"
    done_intervals = AUDIO / f"{vid}.intervals.jsonl"
    if done_summary.exists() and done_intervals.exists():
        try:
            prior = json.loads(done_summary.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            prior = None
        if (isinstance(prior, dict) and prior.get("status") == "complete"
                and prior.get("interval_coverage_complete") is True):
            print(f"[audio] {vid}: already complete, skipping")
            return prior

    data, sr = sf.read(str(path), always_2d=True, dtype="float64")
    n_samples, n_ch = data.shape
    mono = data.mean(axis=1)
    duration = n_samples / sr

    n_intervals = int(math.ceil(duration * FPS - 1e-9))
    bounds = [int(round(n * sr / FPS)) for n in range(n_intervals + 1)]
    lens = [bounds[i + 1] - bounds[i] for i in range(n_intervals)]
    max_len = max(lens) if lens else 0
    if max_len == 0:
        return {"status": "failed", "reason": "zero-length audio"}

    # Build an interval x sample matrix (bounded: ~1200 x 1470 for a 40 s short)
    mat = np.zeros((n_intervals, max_len), dtype=np.float64)
    for i in range(n_intervals):
        seg = mono[bounds[i]: bounds[i + 1]]
        mat[i, : len(seg)] = seg

    win = np.hanning(max_len)
    windowed = mat * win
    rms = np.sqrt((mat ** 2).mean(axis=1))
    peak = np.abs(mat).max(axis=1)

    spec = np.abs(np.fft.rfft(windowed, axis=1)) ** 2
    freqs = np.fft.rfftfreq(max_len, d=1.0 / sr)
    total = spec.sum(axis=1)
    safe_total = np.where(total > 0, total, 1.0)
    centroid = (spec * freqs).sum(axis=1) / safe_total
    cumsum = np.cumsum(spec, axis=1)
    rolloff_idx = (cumsum < 0.85 * cumsum[:, -1:]).sum(axis=1)
    rolloff = freqs[np.clip(rolloff_idx, 0, len(freqs) - 1)]
    with np.errstate(divide="ignore", invalid="ignore"):
        flatness = np.exp(np.log(np.where(spec > 0, spec, 1e-12)).mean(axis=1)) / np.where(
            spec.mean(axis=1) > 0, spec.mean(axis=1), 1e-12
        )
    zcr = (np.abs(np.diff(np.signbit(mat), axis=1)).sum(axis=1) / np.maximum(lens, 1))

    # onset/transient: positive RMS derivative, adaptively thresholded
    onset = np.zeros(n_intervals)
    onset[1:] = np.maximum(0.0, np.diff(rms))
    thr = float(np.mean(onset) + 2.0 * np.std(onset)) if n_intervals > 3 else float("inf")
    transient = onset > max(thr, 1e-4)

    silent = rms < SETTINGS["analysis"]["silence_rms_threshold"]

    out_path = AUDIO / f"{vid}.intervals.jsonl"
    tmp = out_path.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for i in range(n_intervals):
            rec = {
                "audio_interval_id": f"{vid}_A{i:06d}",
                "canonical_index": i,
                "time_start_s": round(i / FPS, 6),
                "time_end_s": round((i + 1) / FPS, 6),
                "sample_range": [bounds[i], bounds[i + 1]],
                "samples_in_window": lens[i],
                "zero_padded": lens[i] < max_len,
                "rms": round(float(rms[i]), 6),
                "rms_dbfs": dbfs(float(rms[i])),
                "peak": round(float(peak[i]), 6),
                "peak_dbfs": dbfs(float(peak[i])),
                "spectral_centroid_hz": round(float(centroid[i]), 2),
                "spectral_rolloff85_hz": round(float(rolloff[i]), 2),
                "spectral_flatness": round(float(flatness[i]), 6),
                "zero_crossing_rate": round(float(zcr[i]), 6),
                "band_fractions": band_fractions(freqs, spec[i]),
                "transient": bool(transient[i]),
                "onset_strength": round(float(onset[i]), 6),
                "silence": bool(silent[i]),
                "method": "exact per-interval Hann-windowed rFFT; RMS/peak in linear amplitude; "
                          "dbFS relative to full scale 1.0",
            }
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    tmp.replace(out_path)

    contextual = contextual_analysis(mono, sr)

    summary = {
        "status": "complete",
        "video_id": vid,
        "generated_at_utc": now_utc(),
        "source_file": path.name,
        "sample_rate_hz": sr,
        "channels": n_ch,
        "duration_s": round(duration, 6),
        "canonical_intervals": n_intervals,
        "expected_intervals": int(math.ceil(duration * FPS)),
        "interval_coverage_complete": n_intervals == int(math.ceil(duration * FPS)),
        "energy": {
            "mean_rms": round(float(rms.mean()), 6),
            "mean_rms_dbfs": dbfs(float(rms.mean())),
            "peak_amplitude": round(float(peak.max()), 6),
            "peak_dbfs": dbfs(float(peak.max())),
            "loudness_range_dbfs": round(dbfs(float(np.percentile(rms, 95))) - dbfs(float(np.percentile(rms, 5))), 3),
        },
        "silence": {
            "silent_intervals": int(silent.sum()),
            "silent_fraction": round(float(silent.mean()), 4),
            "threshold_linear_rms": SETTINGS["analysis"]["silence_rms_threshold"],
            "threshold_dbfs": round(SILENCE_DBFS, 2),
        },
        "transients": {
            "transient_intervals": int(transient.sum()),
            "transient_rate_per_s": round(float(transient.sum()) / max(duration, 1e-9), 3),
            "adaptive_threshold": round(thr, 6) if math.isfinite(thr) else None,
        },
        "contextual": contextual,
        "voice": {
            "status": "unavailable",
            "reason": "no ASR pass has been run for this video yet; transcription must come from a real "
                      "speech-recognition model, so it is left explicitly unavailable rather than guessed",
        },
    }
    (AUDIO / f"{vid}.audio-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"[audio] {vid}: {n_intervals} intervals, mean RMS {summary['energy']['mean_rms_dbfs']} dBFS")
    return summary


def contextual_analysis(mono: np.ndarray, sr: int) -> dict:
    """Tempo, beats and onset envelope using an overlapping STFT (separate grid)."""
    try:
        import librosa
    except Exception as exc:
        return {"status": "unavailable", "reason": f"librosa not importable: {exc}"}

    try:
        onset_env = librosa.onset.onset_strength(y=mono.astype(np.float32), sr=sr)
        tempo, beats = librosa.beat.beat_track(onset_envelope=onset_env, sr=sr, units="time")
        tempo_val = float(np.atleast_1d(tempo)[0])
        return {
            "status": "complete",
            "method": "librosa onset_strength + beat_track on an overlapping STFT grid",
            "tempo_bpm": round(tempo_val, 2),
            "beat_times_s": [round(float(b), 4) for b in np.atleast_1d(beats)[:400]],
            "beat_count": int(len(np.atleast_1d(beats))),
            "beat_interval_median_s": (
                round(float(np.median(np.diff(np.atleast_1d(beats)))), 4)
                if len(np.atleast_1d(beats)) > 1 else None
            ),
            "onset_envelope_mean": round(float(onset_env.mean()), 6),
            "onset_envelope_max": round(float(onset_env.max()), 6),
            "grid": "overlapping STFT; NOT the canonical 30 fps interval grid",
        }
    except Exception as exc:
        return {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}"}


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage 8b audio analysis")
    ap.add_argument("--only", nargs="*")
    args = ap.parse_args()
    vids = args.only or [p.stem for p in sorted(AUDIO.glob("*.flac"))]
    if not vids:
        print("no extracted audio found; run extract_audio.py first")
        sys.exit(2)
    for v in vids:
        analyse(v)


if __name__ == "__main__":
    sys.exit(main())
