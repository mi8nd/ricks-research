#!/usr/bin/env python
"""Stage 12 - Build the master knowledge base.

Bounded-memory by design: the `videos` array is written incrementally, one video at a
time, so peak RAM is one video's data (~1-2 MB), not twenty-four thousand frames.

Frame-level representation model (documented in the output under `frame_data_model`):
  * every canonical frame appears in `videos[].frames[]` with its ID, timestamp, source
    frame link, sample kind, a digest of its numeric measurements, a digest of its AI
    interpretation, and the audio interval features;
  * the authoritative full measurement/interpretation records stay in their per-video
    JSONL shards, whose paths and SHA-256 hashes are recorded so nothing is lost.

Writes:
  knowledge-base/ricks_clips_style_bible.json
  knowledge-base/analysis-manifest.json
"""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
R = PROJECT_ROOT / "research"
KB = PROJECT_ROOT / "knowledge-base"
SETTINGS = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
FPS = SETTINGS["canonical_timeline"]["fps"]

# Portable tool paths: Windows venv layout vs POSIX, and a yt-dlp path that only exists on
# the acquisition host. Missing tools are recorded as unavailable, never invented.
_PY = PROJECT_ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
if not _PY.exists():
    _PY = Path(sys.executable)
_YTDLP = Path(SETTINGS.get("binaries", {}).get("ytdlp", ""))


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(p: Path) -> str | None:
    if not p.exists():
        return None
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for block in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return out


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def tool_version(cmd: list[str]) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return (r.stdout or r.stderr).splitlines()[0].strip()
    except Exception:
        return "unavailable"


def q(v, nd=4):
    if v is None:
        return None
    try:
        return round(float(v), nd)
    except (TypeError, ValueError):
        return None


def video_block(entry: dict) -> dict:
    vid = entry["video_id"]
    fdir = R / "extracted-frames" / vid
    ext = read_json(fdir / "extraction-report.json")
    streams = read_json(R / "metadata" / f"{vid}.streams.json")
    canonical = read_jsonl(fdir / "canonical-timeline.jsonl")
    metrics = read_jsonl(R / "frame-metrics" / f"{vid}.metrics.jsonl")
    interp = read_jsonl(R / "frame-interpretations" / f"{vid}.interpretations.jsonl")
    pairs = read_jsonl(R / "motion-analysis" / f"{vid}.pairs.jsonl")
    shots = read_json(R / "motion-analysis" / f"{vid}.shots.json")
    audio_sum = read_json(R / "extracted-audio" / f"{vid}.audio-summary.json")
    audio_int = read_jsonl(R / "extracted-audio" / f"{vid}.intervals.jsonl")
    story = read_json(R / "storytelling" / f"{vid}.structure.json")

    by_i = {m["source_frame_index"]: m for m in metrics if "source_frame_index" in m}
    ip_by_src = {i["source_frame_index"]: i for i in interp if "source_frame_index" in i}
    au_by_i = {a["canonical_index"]: a for a in audio_int if "canonical_index" in a}
    motion_by_to = {p.get("to_index"): p for p in pairs if p.get("to_index") is not None}

    frames = []
    for c in canonical:
        idx = c["canonical_index"]
        m = by_i.get(c["source_frame_index"], {})
        ip = ip_by_src.get(c["source_frame_index"], {})
        au = au_by_i.get(idx, {})
        mo = motion_by_to.get(c["source_frame_index"], {})
        col = m.get("color", {}) if isinstance(m.get("color"), dict) else {}
        bri = m.get("brightness", {}) if isinstance(m.get("brightness"), dict) else {}
        qual = m.get("quality", {}) if isinstance(m.get("quality"), dict) else {}
        outl = m.get("outlines", {}) if isinstance(m.get("outlines"), dict) else {}
        flow = mo.get("flow", {}) if isinstance(mo.get("flow"), dict) else {}

        digest = {
            "frame_id": c["canonical_frame_id"],
            "i": idx,
            "t": c["time_seconds"],
            "source_frame_id": c["source_frame_id"],
            "sample_kind": c["sample_kind"],
        }
        if col:
            digest["rgb"] = col.get("mean_rgb", {}).get("value") if isinstance(col.get("mean_rgb"), dict) else None
            hsv = col.get("hsv") or {}
            digest["sat"] = hsv.get("mean_saturation_0_1")
            digest["hue"] = hsv.get("mean_hue_deg")
            digest["warm"] = (col.get("warm_cool") or {}).get("warm_fraction")
            digest["cct_k"] = ((col.get("apparent_colour_temperature") or {}).get("value_kelvin"))
        if bri:
            lum = bri.get("luma") or {}
            digest["luma"] = lum.get("mean_0_1")
            digest["contrast"] = (bri.get("contrast") or {}).get("std_0_1")
            digest["clip_hi"] = (bri.get("clipping") or {}).get("high_clip_fraction")
            digest["clip_lo"] = (bri.get("clipping") or {}).get("low_clip_fraction")
        if qual:
            digest["sharp"] = (qual.get("sharpness") or {}).get("laplacian_variance")
            digest["edge"] = (qual.get("edges") or {}).get("canny_edge_fraction")
            digest["noise"] = (qual.get("noise") or {}).get("highpass_sigma")
        if outl:
            digest["dark"] = outl.get("dark_pixel_fraction", {}).get("value") if isinstance(outl.get("dark_pixel_fraction"), dict) else None
        if flow:
            digest["motion_px"] = flow.get("mean_magnitude_px")
        if mo:
            digest["cam"] = (mo.get("camera_vs_scene") or {}).get("verdict")
            digest["cut"] = (mo.get("cut_evidence") or {}).get("is_hard_cut")
        if au:
            digest["rms"] = au.get("rms")
            digest["rms_db"] = au.get("rms_dbfs")
            digest["sil"] = au.get("silence")
            digest["tr"] = au.get("transient")
        if ip:
            digest["ai"] = {
                "d": str(ip.get("scene_description", ""))[:420],
                "chars": ip.get("character_count"),
                "conf": ip.get("confidence"),
                "model": ip.get("model"),
            }
        frames.append(digest)

    n_int = len(interp)
    n_expect = len(canonical)
    n_source = (ext or {}).get("source_frame_count") or 0
    stage_states = {
        "inventory": "complete",
        "inspection": "complete" if streams else "pending",
        "frame_extraction": "complete" if ext and ext.get("status") == "complete" else "pending",
        "contact_sheets": "complete" if (R / "contact-sheets" / vid / "_sheets-manifest.json").exists() else "pending",
        "frame_metrics": "complete" if len(metrics) == n_source and metrics else "partial" if metrics else "pending",
        "ai_interpretation": "complete" if n_int >= n_source and n_source else "partial" if n_int else "pending",
        "audio": "complete" if audio_sum and audio_sum.get("status") == "complete" else "pending",
        "motion": "complete" if pairs else "pending",
        "storytelling": "complete" if story else "pending",
    }

    coverage = {
        "expected_frames": n_expect,
        "source_frames": n_source,
        "extracted_frames": (ext or {}).get("source_frame_count") or 0,
        "analyzed_frames": len(metrics),
        "interpreted_frames": n_int,
        "missing_frames": max(n_source - len(metrics), 0),
        "audio_intervals_expected": (audio_sum or {}).get("expected_intervals") or 0,
        "audio_intervals_present": len(audio_int),
        "missing_audio_intervals": max(((audio_sum or {}).get("expected_intervals") or 0) - len(audio_int), 0),
    }

    block = {
        "metadata": {
            "video_id": vid,
            "url": entry.get("url"),
            "title": entry.get("title"),
            "description": entry.get("description"),
            "published_at": entry.get("published_at"),
            "duration_seconds": entry.get("duration_seconds"),
            "view_count": entry.get("view_count"),
            "like_count": entry.get("like_count"),
            "comment_count": entry.get("comment_count"),
            "source_resolution": entry.get("source_resolution"),
            "original_fps": entry.get("original_fps"),
            "original_audio": entry.get("original_audio"),
            "rank": entry.get("rank"),
            "metadata_collected_at_utc": entry.get("metadata_collected_at_utc"),
        },
        "media_inspection": {
            "container": (streams or {}).get("container"),
            "video_stream": ((streams or {}).get("video_streams") or [None])[0],
            "audio_stream": ((streams or {}).get("audio_streams") or [None])[0],
            "frame_timeline": (streams or {}).get("frame_timeline"),
            "integrity": (streams or {}).get("integrity"),
        },
        "frame_data": {
            "canonical_timeline_file": f"research/extracted-frames/{vid}/canonical-timeline.jsonl",
            "metrics_file": f"research/frame-metrics/{vid}.metrics.jsonl",
            "interpretations_file": f"research/frame-interpretations/{vid}.interpretations.jsonl",
            "audio_intervals_file": f"research/extracted-audio/{vid}.intervals.jsonl",
            "motion_pairs_file": f"research/motion-analysis/{vid}.pairs.jsonl",
            "frame_manifest_file": f"research/extracted-frames/{vid}/frames.manifest.jsonl",
            "counts": coverage,
        },
        "frames": frames,
        "motion_analysis": shots,
        "audio_analysis": audio_sum,
        "story_structure": story,
        "visual_analysis": summarize_visual(metrics),
        "coverage": coverage,
        "analysis_status": {
            "stage_states": stage_states,
            "limitations": [l for l, ok in [
                ("AI interpretation incomplete for this video", n_int >= n_source and n_source),
                ("motion analysis missing", bool(pairs)),
                ("audio analysis missing", bool(audio_sum)),
                ("storytelling analysis missing", bool(story)),
            ] if not ok],
        },
    }
    return block


def summarize_visual(metrics: list[dict]) -> dict | None:
    if not metrics:
        return None
    luma, sat, sharp, edge, dark = [], [], [], [], []
    for m in metrics:
        try:
            luma.append(m["brightness"]["luma"]["mean_0_1"])
            sat.append(m["color"]["hsv"]["mean_saturation_0_1"])
            sharp.append(m["quality"]["sharpness"]["laplacian_variance"])
            edge.append(m["quality"]["edges"]["canny_edge_fraction"])
            dark.append(m["outlines"]["dark_pixel_fraction"]["value"])
        except (KeyError, TypeError):
            continue
    def stats(xs):
        if not xs:
            return None
        xs = sorted(xs)
        return {
            "n": len(xs),
            "mean": round(statistics.fmean(xs), 4),
            "median": round(statistics.median(xs), 4),
            "p10": round(xs[int(0.10 * (len(xs) - 1))], 4),
            "p90": round(xs[int(0.90 * (len(xs) - 1))], 4),
            "min": round(xs[0], 4),
            "max": round(xs[-1], 4),
        }
    return {
        "source": "measured",
        "method": "per-frame metrics aggregated over every analysed frame of this video",
        "luma_mean_0_1": stats(luma),
        "saturation_mean_0_1": stats(sat),
        "sharpness_laplacian_variance": stats(sharp),
        "edge_fraction": stats(edge),
        "dark_pixel_fraction": stats(dark),
    }


def main() -> None:
    KB.mkdir(parents=True, exist_ok=True)
    ranking = read_json(R / "selected-videos" / "top20-ranking.json")
    if not ranking:
        raise SystemExit("missing top20-ranking.json; run Stage 3 build first")
    selection = read_json(R / "selected-videos" / "analysis-selection.json") or {}
    # The analysed set applies the documented replacement of the unavailable
    # RVnC1DSfK30 with WbRdDyaPuAU, without rewriting the frozen ranking.
    entries = selection.get("ranking") or ranking.get("ranking", [])
    channel_info = read_json(R / "channel-inventory" / "channel-info.json") or {}
    inventory = read_json(R / "channel-inventory" / "full-inventory.json") or {}

    project = {
        "name": "Ricks Clips exhaustive video research",
        "version": "1.0.0",
        "generated_at_utc": now_utc(),
        "authorization": {
            "DEMO_AUTHORIZED": False,
            "ANIMATION_PRODUCTION_UNLOCKED": False,
            "RESEARCH_COMPLETE": False,
            "PAID_SERVICES_AUTHORIZED": False,
        },
        "tool_versions": {
            "python": tool_version([str(_PY), "--version"]),
            "ffmpeg": tool_version([SETTINGS["binaries"]["ffmpeg"], "-version"]),
            "ffprobe": tool_version([SETTINGS["binaries"]["ffprobe"], "-version"]),
            "yt_dlp": (tool_version([str(_YTDLP), "--version"]) if _YTDLP.exists()
                       else "not used on this host"),
        },
        "processing_dates": {"inventory": channel_info.get("collected_at_utc"), "master_build": now_utc()},
        "source_provenance": {
            "method": "public metadata via yt-dlp; media analysed from user-authorized local files",
            "collected_at_utc": channel_info.get("collected_at_utc"),
            "tool": "yt-dlp",
            "tool_version": channel_info.get("ytdlp_version"),
            "note": "No DRM or access restriction was bypassed. No paid service was used.",
        },
        "frame_data_model": {
            "authoritative_full_records": "per-video JSONL shards listed under videos[].frame_data",
            "master_json_contains": "one digest record per canonical frame (id, time, source link, "
                                    "key measurements, AI description digest)",
            "why": "keeps the master file loadable on an 8 GB machine while still representing every frame",
        },
    }

    channel = {
        "handle": channel_info.get("channel_handle"),
        "url": channel_info.get("channel_url"),
        "channel_id": channel_info.get("shorts_tab_channel_id"),
        "inventory_snapshot": {
            "shorts_entries": inventory.get("shorts_tab_entries"),
            "eligible_shorts": inventory.get("eligible_short_records"),
            "long_form_excluded": inventory.get("long_form_entries_seen"),
            "collected_at_utc": channel_info.get("collected_at_utc"),
        },
    }

    rankings = {
        "method": ranking.get("method"),
        "metric": ranking.get("metric"),
        "snapshot_at_utc": ranking.get("generated_at_utc"),
        "selected_count": selection.get("analysed_count") or ranking.get("selected_count"),
        "entries": entries,
        "completeness_note": ranking.get("snapshot_note"),
        "analysed_selection_note": selection.get("reason"),
    }

    out_path = KB / "ricks_clips_style_bible.json"
    with out_path.open("w", encoding="utf-8") as fh:
        fh.write('{\n"project": ')
        fh.write(json.dumps(project, ensure_ascii=False))
        fh.write(',\n"channel": ')
        fh.write(json.dumps(channel, ensure_ascii=False))
        fh.write(',\n"ranking": ')
        fh.write(json.dumps(rankings, ensure_ascii=False))
        fh.write(',\n"videos": [\n')
        for i, e in enumerate(entries):
            if i:
                fh.write(",\n")
            fh.write(json.dumps(video_block(e), ensure_ascii=False))
            print(f"[master] wrote video {i+1}/{len(entries)} {e['video_id']}")
        fh.write("\n],\n")

        fh.write('"cross_video": ')
        cross = read_json(R / "cross-video-analysis" / "cross-video.json") or {
            "method": "not yet computed (requires all 20 individual analyses)",
            "sample_size": len(entries),
            "descriptive_statistics": None,
            "shared_patterns": [],
            "outliers": [],
            "correlations": [],
            "causation_note": "Public view counts do not establish causation. No retention data is available.",
        }
        fh.write(json.dumps(cross, ensure_ascii=False))
        fh.write(',\n"production_specification": ')
        prod = read_json(R / "cross-video-analysis" / "production-specification.json") or {
            "rules": [],
            "unvalidated_assumptions": [
                "No production rule is emitted until measured evidence and AI interpretations exist.",
            ],
            "note": "Intentionally empty: rules require frame-level support that does not exist yet.",
        }
        fh.write(json.dumps(prod, ensure_ascii=False))
        fh.write(',\n"validation": ')
        val = read_json(KB / "validation-report.json") or {
            "overall_status": "incomplete",
            "coverage": {"expected_frames": 0, "extracted_frames": 0, "analyzed_frames": 0,
                         "interpreted_frames": 0, "missing_frames": 0},
            "checks": [],
        }
        fh.write(json.dumps(val, ensure_ascii=False))
        fh.write("\n}\n")

    # manifest of every research artifact
    artifacts = []
    for p in sorted(R.rglob("*")):
        if p.is_file():
            artifacts.append({
                "path": str(p.relative_to(PROJECT_ROOT)).replace("\\", "/"),
                "bytes": p.stat().st_size,
                "sha256": sha256_file(p),
            })
    manifest = {
        "generated_at_utc": now_utc(),
        "artifact_count": len(artifacts),
        "total_bytes": sum(a["bytes"] for a in artifacts),
        "artifacts": artifacts,
        "immutability_note": "Hashes are the record of what was verified. A changed hash without a new "
                            "attempt number is a validation failure.",
    }
    (KB / "analysis-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # Publish the formal schema alongside the master JSON (required deliverable).
    (KB / "schema.json").write_text(
        (PROJECT_ROOT / "config" / "analysis-schema.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    print(f"[master] wrote {out_path.name} ({out_path.stat().st_size/1e6:.1f} MB), "
          f"{len(artifacts)} artifacts hashed")


if __name__ == "__main__":
    main()
