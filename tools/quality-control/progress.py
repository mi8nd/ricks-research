#!/usr/bin/env python
"""Live progress, ETA, and health reporting for the Ricks Clips research pipeline.

This tool is read-only unless ``--write``/``--watch`` is used. It never edits research
data. It reports what exists on disk, what is still missing, and whether the data that
does exist is structurally healthy.

Usage:
  python tools/quality-control/progress.py
  python tools/quality-control/progress.py --json
  python tools/quality-control/progress.py --write
  python tools/quality-control/progress.py --watch --interval 30
  python tools/quality-control/progress.py --health

Outputs (when writing):
  reports/progress.md
  reports/progress.json
  reports/health-report.json  (only with --health)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
R = PROJECT_ROOT / "research"
REPORTS = PROJECT_ROOT / "reports"
LOGS = PROJECT_ROOT / "logs"
STATE_PATH = LOGS / "pipeline-state.json"

STAGE_ORDER = [
    "inspect", "frames", "audio_extract", "sheets", "metrics", "interpret",
    "audio_analyze", "motion", "story", "cross", "master", "validate",
]

STAGE_LABELS = {
    "inspect": "inspect",
    "frames": "frames",
    "audio_extract": "audio_extract",
    "sheets": "sheets",
    "metrics": "metrics",
    "interpret": "interpret",
    "audio_analyze": "audio_analyze",
    "motion": "motion",
    "story": "story",
    "cross": "cross",
    "master": "master",
    "validate": "validate",
}

# Approximate effort budgets, in seconds, measured from the completed stages and the
# benchmarked rates in PROJECT_MAP.md. They are used only for a weighted percentage and
# a remaining-time estimate; they are not presented as measured facts.
STAGE_BUDGET_SECONDS = {
    "inspect": 11 * 60,
    "frames": 86 * 60,
    "audio_extract": 1 * 60,
    "sheets": 92 * 60,
    "metrics": int(10.5 * 3600),
    "interpret": int(4.0 * 3600),
    "audio_analyze": 26 * 60,
    "motion": int(4.3 * 3600),
    "story": 20 * 60,
    "cross": 5 * 60,
    "master": 5 * 60,
    "validate": 5 * 60,
}

# Conservative steady-state rates (units per second) used when no live rate is available.
DEFAULT_RATES = {
    "inspect": 20 / (11 * 60),
    "frames": 38912 / (86 * 60),
    "audio_extract": 20 / 60,
    "sheets": 35910 / (92 * 60),
    "metrics": 1.35,
    "interpret": 2.6,
    "audio_analyze": 23.0,
    "motion": 2.5,
    "story": 20 / (20 * 60),
}


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_now() -> datetime:
    return datetime.now().astimezone()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        text = value.replace("Z", "+00:00")
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def pid_alive(pid: Any) -> bool:
    """Return True only when the process exists. Used to detect stale runner state."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED
            if not handle:
                return False
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read_text_auto(path: Path) -> str:
    """Read UTF-8 or UTF-16 text. PowerShell's Tee-Object writes UTF-16LE.

    A file being appended to can end mid-character; decode defensively instead of
    failing the whole report.
    """
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        if len(raw) % 2 == 1:
            raw = raw[:-1]
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            return raw.decode("utf-16", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def read_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def file_birth_epoch(path: Path | None) -> float | None:
    """Creation time where the platform exposes it; None elsewhere.

    Windows keeps creation time in st_ctime. On other platforms st_ctime is inode
    change time, so it is deliberately not used.
    """
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    birth = getattr(st, "st_birthtime", None)
    if birth is None and os.name == "nt":
        birth = st.st_ctime
    return float(birth) if birth else None


def jsonl_stats(path: Path, id_key: str | None = None, index_key: str | None = None) -> dict:
    """Count JSONL records without loading the whole file into memory.

    A file that is being appended to may end with a partial line. That partial line is
    reported separately as ``trailing_partial`` rather than being treated as corruption.
    """
    stats = {
        "exists": path.exists(),
        "bytes": 0,
        "lines": 0,
        "valid": 0,
        "parse_errors": 0,
        "trailing_partial": 0,
        "unique": 0,
        "duplicates": 0,
        "first_index": None,
        "last_index": None,
        "contiguous": False,
        "last_line": None,
        "ends_newline": False,
    }
    if not path.exists():
        return stats

    stats["bytes"] = path.stat().st_size
    ids: set[Any] = set()
    indexes: list[int] = []
    last_line = ""
    ends_newline = False
    try:
        with path.open("rb") as raw:
            if stats["bytes"]:
                raw.seek(-1, os.SEEK_END)
                ends_newline = raw.read(1) == b"\n"
        stats["ends_newline"] = ends_newline

        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                last_line = line
                if not line.strip():
                    continue
                stats["lines"] += 1
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    stats["parse_errors"] += 1
                    continue
                if not isinstance(obj, dict):
                    stats["parse_errors"] += 1
                    continue
                stats["valid"] += 1
                if id_key:
                    value = obj.get(id_key)
                    if value is not None:
                        if value in ids:
                            stats["duplicates"] += 1
                        else:
                            ids.add(value)
                if index_key:
                    value = obj.get(index_key)
                    if isinstance(value, int):
                        indexes.append(value)
    except OSError:
        return stats

    stats["unique"] = len(ids)
    stats["last_line"] = last_line.strip()[:300] if last_line else None

    # If the file does not end in a newline, the final line is likely still being written.
    # Do not count it as a parse error; it will be completed or replaced by the writer.
    if not ends_newline and last_line and last_line.strip():
        try:
            json.loads(last_line)
        except json.JSONDecodeError:
            stats["parse_errors"] = max(0, stats["parse_errors"] - 1)
            stats["trailing_partial"] = 1

    if indexes:
        stats["first_index"] = indexes[0]
        stats["last_index"] = indexes[-1]
        stats["contiguous"] = indexes == list(range(len(indexes)))
    return stats


def read_run_start(log_path: Path | None = None) -> datetime | None:
    """Read the last ``run_all start`` marker, if present."""
    log = log_path if log_path is not None else LOGS / "run_all.log"
    if not log.exists():
        return None
    try:
        lines = read_text_auto(log).splitlines()[-400:]
    except OSError:
        return None
    for line in reversed(lines):
        marker = "===== run_all start "
        if marker in line:
            value = line.split(marker, 1)[1].split("=====", 1)[0].strip()
            return parse_iso(value)
    return None


def fmt_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0 or seconds != seconds:
        return "unknown"
    seconds = int(round(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def pct(done: float, total: float) -> float:
    if not total:
        return 0.0
    return max(0.0, min(100.0, 100.0 * done / total))


class ProgressReader:
    """Read-only view of the research tree rooted at ``root``."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.r = self.root / "research"
        self.reports = self.root / "reports"
        self.logs = self.root / "logs"

    # ---------- inputs ----------
    def load_videos(self) -> list[dict]:
        selection = self.r / "selected-videos" / "analysis-selection.json"
        fallback = self.r / "selected-videos" / "top20-ranking.json"
        path = selection if selection.exists() else fallback
        if not path.exists():
            return []
        doc = read_json(path) or {}
        entries = doc.get("ranking") or []
        videos = []
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("video_id"):
                continue
            videos.append({
                "rank": entry.get("rank"),
                "video_id": entry["video_id"],
                "title": entry.get("title") or "",
                "duration_seconds": entry.get("duration_seconds"),
                "source_resolution": entry.get("source_resolution"),
                "original_fps": entry.get("original_fps"),
                "original_rank": entry.get("original_rank"),
            })
        return videos

    def read_state(self) -> dict | None:
        state = read_json(self.logs / "pipeline-state.json")
        if not state:
            return None
        alive = pid_alive(state.get("pid"))
        state["pid_alive"] = alive
        state["stale"] = state.get("status") == "running" and not alive
        return state

    # ---------- per-video ----------
    def video_report(self, entry: dict) -> dict:
        vid = entry["video_id"]
        fdir = self.r / "extracted-frames" / vid
        ext = read_json(fdir / "extraction-report.json") or {}
        manifest = jsonl_stats(fdir / "frames.manifest.jsonl", "source_frame_id", "source_frame_index")
        canonical = jsonl_stats(fdir / "canonical-timeline.jsonl", "canonical_frame_id", "canonical_index")
        metrics = jsonl_stats(self.r / "frame-metrics" / f"{vid}.metrics.jsonl",
                              "source_frame_id", "source_frame_index")
        interp = jsonl_stats(self.r / "frame-interpretations" / f"{vid}.interpretations.jsonl",
                             "frame_id", "source_frame_index")
        audio_sum = read_json(self.r / "extracted-audio" / f"{vid}.audio-summary.json") or {}
        intervals = jsonl_stats(self.r / "extracted-audio" / f"{vid}.intervals.jsonl",
                                "canonical_index", "canonical_index")
        pairs = jsonl_stats(self.r / "motion-analysis" / f"{vid}.pairs.jsonl",
                            "pair_id", None)
        shots = read_json(self.r / "motion-analysis" / f"{vid}.shots.json") or {}
        story = read_json(self.r / "storytelling" / f"{vid}.structure.json") or {}
        sheets = read_json(self.r / "contact-sheets" / vid / "_sheets-manifest.json") or {}
        ckpt = read_json(self.r / "frame-metrics" / f"{vid}.checkpoint.json") or {}

        source_frames = int(ext.get("source_frame_count") or manifest["lines"] or 0)
        canonical_positions = int(ext.get("canonical_positions") or canonical["lines"] or 0)
        metrics_done = min(metrics["unique"] or metrics["valid"], source_frames) if source_frames else 0
        interp_done = min(interp["unique"] or interp["valid"], source_frames) if source_frames else 0
        # Every canonical position needs one audio interval. The summary is only written
        # after audio_analyze, so fall back to the canonical timeline before that stage.
        audio_expected = int(audio_sum.get("expected_intervals") or canonical_positions or source_frames or 0)
        audio_done = intervals["valid"]
        motion_expected = max(source_frames - 1, 0)
        motion_done = pairs["valid"]

        inspect_done = ((self.r / "metadata" / f"{vid}.streams.json").exists()
                        or (self.r / "metadata" / f"{vid}.ffprobe.json").exists())
        media_done = (self.r / "original-media" / f"{vid}.mp4").exists()
        audio_extract_done = (self.r / "extracted-audio" / f"{vid}.flac").exists()
        sheets_complete = bool(sheets.get("complete"))
        sheets_done = canonical_positions if sheets_complete else min(
            int(sheets.get("sheets") or 0) * int(sheets.get("frames_per_sheet") or 60),
            canonical_positions,
        )
        metrics_complete = bool(source_frames and metrics_done >= source_frames)
        interp_complete = bool(source_frames and interp_done >= source_frames)
        audio_complete = bool(audio_expected and audio_done >= audio_expected
                              and audio_sum.get("status") == "complete")
        motion_complete = bool(motion_expected and motion_done >= motion_expected
                               and shots.get("source_frame_count"))
        story_complete = story.get("status") == "complete"

        if not source_frames:
            phase = "not extracted"
        elif not metrics_complete:
            phase = f"metrics {metrics_done:,}/{source_frames:,}"
        elif not interp_complete:
            phase = f"AI {interp_done:,}/{source_frames:,}"
        elif not audio_complete:
            phase = f"audio {audio_done:,}/{audio_expected:,}"
        elif not motion_complete:
            phase = f"motion {motion_done:,}/{motion_expected:,}"
        elif not story_complete:
            phase = "story pending"
        elif not sheets_complete:
            phase = "sheets pending"
        elif not inspect_done:
            phase = "inspect pending"
        else:
            phase = "complete"

        warnings = []
        if metrics["parse_errors"]:
            warnings.append(f"metrics parse errors: {metrics['parse_errors']}")
        if metrics["duplicates"]:
            warnings.append(f"metrics duplicate ids: {metrics['duplicates']}")
        if interp["parse_errors"]:
            warnings.append(f"interp parse errors: {interp['parse_errors']}")
        if interp["duplicates"]:
            warnings.append(f"interp duplicate ids: {interp['duplicates']}")
        if ckpt and ckpt.get("next_index") is not None and ckpt.get("total") is not None:
            if int(ckpt["next_index"]) > int(ckpt["total"]):
                warnings.append("metrics checkpoint exceeds total")
        if metrics["trailing_partial"]:
            warnings.append("metrics file ends with a partial line (writer active or interrupted)")
        if interp["trailing_partial"]:
            warnings.append("interpretation file ends with a partial line (writer active or interrupted)")

        return {
            "rank": entry.get("rank"),
            "video_id": vid,
            "title": entry.get("title") or "",
            "source_resolution": entry.get("source_resolution"),
            "original_fps": entry.get("original_fps"),
            "media": media_done,
            "inspect": inspect_done,
            "source_frames": source_frames,
            "manifest_frames": manifest["lines"],
            "manifest_contiguous": manifest["contiguous"],
            "manifest_duplicates": manifest["duplicates"],
            "canonical_positions": canonical_positions,
            "canonical_contiguous": canonical["contiguous"],
            "canonical_duplicates": canonical["duplicates"],
            "metrics_done": metrics_done,
            "metrics_lines": metrics["valid"],
            "metrics_parse_errors": metrics["parse_errors"],
            "metrics_duplicates": metrics["duplicates"],
            "metrics_trailing_partial": metrics["trailing_partial"],
            "metrics_checkpoint": ckpt or None,
            "metrics_complete": metrics_complete,
            "interp_done": interp_done,
            "interp_parse_errors": interp["parse_errors"],
            "interp_duplicates": interp["duplicates"],
            "interp_trailing_partial": interp["trailing_partial"],
            "interp_complete": interp_complete,
            "audio_expected": audio_expected,
            "audio_done": audio_done,
            "audio_duplicates": intervals["duplicates"],
            "audio_contiguous": intervals["contiguous"],
            "audio_complete": audio_complete,
            "audio_extracted": audio_extract_done,
            "motion_expected": motion_expected,
            "motion_done": motion_done,
            "motion_duplicates": pairs["duplicates"],
            "motion_complete": motion_complete,
            "story_complete": story_complete,
            "sheets_complete": sheets_complete,
            "sheets_done": sheets_done,
            "phase": phase,
            "warnings": warnings,
            "complete": bool(
                inspect_done and media_done and metrics_complete and interp_complete
                and audio_complete and motion_complete and story_complete and sheets_complete
            ),
        }

    # ---------- aggregate ----------
    def stage_units(self, reports: list[dict]) -> dict[str, tuple[float, float]]:
        source = sum(r["source_frames"] for r in reports)
        canonical = sum(r["canonical_positions"] for r in reports)
        return {
            "inspect": (sum(1 for r in reports if r["inspect"]), len(reports)),
            "frames": (sum(r["manifest_frames"] for r in reports), source),
            "audio_extract": (sum(1 for r in reports if r["audio_extracted"]), len(reports)),
            "sheets": (sum(r["sheets_done"] for r in reports), canonical),
            "metrics": (sum(r["metrics_done"] for r in reports), source),
            "interpret": (sum(r["interp_done"] for r in reports), source),
            "audio_analyze": (sum(r["audio_done"] for r in reports),
                              sum(r["audio_expected"] for r in reports)),
            "motion": (sum(r["motion_done"] for r in reports),
                       sum(r["motion_expected"] for r in reports)),
            "story": (sum(1 for r in reports if r["story_complete"]), len(reports)),
            "cross": (1 if (self.r / "cross-video-analysis" / "cross-video.json").exists() else 0, 1),
            "master": (1 if (self.root / "knowledge-base" / "ricks_clips_style_bible.json").exists() else 0, 1),
            "validate": (1 if (read_json(self.root / "knowledge-base" / "validation-report.json") or {}
                               ).get("overall_status") == "pass" else 0, 1),
        }

    def aggregate(self, reports: list[dict]) -> dict:
        units = self.stage_units(reports)
        stage_rows = []
        total_weight = 0.0
        done_weight = 0.0
        for stage in STAGE_ORDER:
            done, total = units[stage]
            fraction = (done / total) if total else 0.0
            weight = STAGE_BUDGET_SECONDS.get(stage, 0)
            total_weight += weight
            done_weight += weight * fraction
            stage_rows.append({
                "stage": stage,
                "done": done,
                "total": total,
                "fraction": fraction,
                "percent": pct(done, total),
                "weight_seconds": weight,
            })
        return {
            "generated_at_utc": now_utc(),
            "videos": reports,
            "video_count": len(reports),
            "videos_complete": sum(1 for r in reports if r["complete"]),
            "metrics_videos_complete": sum(1 for r in reports if r["metrics_complete"]),
            "interp_videos_complete": sum(1 for r in reports if r["interp_complete"]),
            "audio_videos_complete": sum(1 for r in reports if r["audio_complete"]),
            "motion_videos_complete": sum(1 for r in reports if r["motion_complete"]),
            "source_frames": sum(r["source_frames"] for r in reports),
            "canonical_positions": sum(r["canonical_positions"] for r in reports),
            "metrics_done": sum(r["metrics_done"] for r in reports),
            "interp_done": sum(r["interp_done"] for r in reports),
            "audio_done": sum(r["audio_done"] for r in reports),
            "audio_expected": sum(r["audio_expected"] for r in reports),
            "motion_done": sum(r["motion_done"] for r in reports),
            "motion_expected": sum(r["motion_expected"] for r in reports),
            "stage_rows": stage_rows,
            "units": {k: {"done": v[0], "total": v[1]} for k, v in units.items()},
            "weighted_percent": pct(done_weight, total_weight),
            "total_weight_seconds": total_weight,
            "done_weight_seconds": done_weight,
        }

    # ---------- current run / ETA ----------
    def current_stage(self, agg: dict, state: dict | None) -> str | None:
        if state and state.get("pid_alive") and state.get("stage") in STAGE_ORDER:
            return state["stage"]
        for row in agg["stage_rows"]:
            if row["fraction"] < 0.999999:
                return row["stage"]
        return None

    def current_units(self, stage: str, vid: str, report: dict) -> tuple[float, float]:
        if stage == "metrics":
            return report["metrics_done"], report["source_frames"]
        if stage == "interpret":
            return report["interp_done"], report["source_frames"]
        if stage == "audio_analyze":
            return report["audio_done"], report["audio_expected"]
        if stage == "motion":
            return report["motion_done"], report["motion_expected"]
        if stage == "story":
            return (1 if report["story_complete"] else 0), 1
        if stage == "sheets":
            return report["sheets_done"], report["canonical_positions"]
        if stage == "frames":
            return report["manifest_frames"], report["source_frames"]
        if stage == "audio_extract":
            return (1 if report["audio_extracted"] else 0), 1
        if stage == "inspect":
            return (1 if report["inspect"] else 0), 1
        return 0, 1

    def current_output_path(self, stage: str, vid: str) -> Path | None:
        """The JSONL that grows while a long stage runs, if there is one."""
        if stage == "metrics":
            return self.r / "frame-metrics" / f"{vid}.metrics.jsonl"
        if stage == "interpret":
            return self.r / "frame-interpretations" / f"{vid}.interpretations.jsonl"
        if stage == "audio_analyze":
            return self.r / "extracted-audio" / f"{vid}.intervals.jsonl"
        if stage == "motion":
            return self.r / "motion-analysis" / f"{vid}.pairs.jsonl"
        return None

    def live_rate(self, stage: str, state: dict | None, report: dict | None) -> float | None:
        if not state or not state.get("pid_alive") or state.get("stage") != stage:
            return None
        if not report:
            return None
        done, _ = self.current_units(stage, report["video_id"], report)
        start = state.get("video_start_units")
        started = state.get("video_started_epoch")
        if not isinstance(start, (int, float)) or not isinstance(started, (int, float)):
            return None
        elapsed = time.time() - float(started)
        # Long AI runs prepare/cache inputs before the first record. The output file is
        # born after that pre-pass, so anchoring on it keeps the rate honest instead of
        # dividing a few records by the whole pre-pass time.
        out = self.current_output_path(stage, report["video_id"])
        birth = file_birth_epoch(out) if out is not None else None
        if birth is not None:
            from_birth = time.time() - max(float(started), birth)
            if from_birth >= 5:
                elapsed = from_birth
        if elapsed < 5 or done <= float(start):
            return None
        return (done - float(start)) / elapsed

    def stage_eta(self, stage: str, agg: dict, state: dict | None,
                  report: dict | None) -> float:
        unit = agg["units"].get(stage, {"done": 0, "total": 0})
        done, total = unit["done"], unit["total"]
        remaining = max(float(total) - float(done), 0.0)
        if remaining <= 0:
            return 0.0
        if stage in ("cross", "master", "validate"):
            return remaining * 300.0
        rate = self.live_rate(stage, state, report)
        if not rate or rate <= 0:
            rate = DEFAULT_RATES.get(stage, 1.0)
        return remaining / rate

    def quota_state(self, agg: dict) -> dict | None:
        """Describe an active free-tier pause and the honest frames/day ceiling."""
        q = read_json(self.r / "frame-interpretations" / "QUOTA_EXHAUSTED.json")
        if not q:
            return None
        until = parse_iso(q.get("retry_after_utc"))
        if not until or until <= datetime.now(timezone.utc):
            return None
        m = re.search(r"limit:\s*(\d+)", str(q.get("detail", "")))
        per_day = int(m.group(1)) if m else 500
        batch = 16
        try:
            cfg = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
            batch = int(cfg["ai_interpretation"]["frames_per_request"])
        except (OSError, KeyError, ValueError, json.JSONDecodeError):
            pass
        unit = agg["units"].get("interpret", {"done": 0, "total": 0})
        remaining = max(int(unit["total"]) - int(unit["done"]), 0)
        frames_per_day = per_day * batch
        return {
            "paused_until_utc": until.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "requests_per_day": per_day,
            "frames_per_request": batch,
            "frames_per_day": frames_per_day,
            "remaining_frames": remaining,
            "api_days_after_reset": (remaining / frames_per_day) if frames_per_day else None,
        }

    def eta(self, agg: dict, state: dict | None) -> dict:
        stage = self.current_stage(agg, state)
        report = None
        if state and state.get("video_id"):
            report = next((r for r in agg["videos"] if r["video_id"] == state["video_id"]), None)
        if stage is None:
            return {"current_stage": None, "stage_seconds": 0.0, "overall_seconds": 0.0,
                    "finish_local": None, "rate": None}
        idx = STAGE_ORDER.index(stage)
        quota = self.quota_state(agg)
        if stage == "interpret" and quota:
            unit = agg["units"].get("interpret", {"done": 0, "total": 0})
            remaining = max(float(unit["total"]) - float(unit["done"]), 0.0)
            pause = max((parse_iso(quota["paused_until_utc"])
                         - datetime.now(timezone.utc)).total_seconds(), 0.0)
            per_day = float(quota["frames_per_day"] or 0)
            stage_seconds = pause + (remaining / per_day * 86400.0 if per_day else 0.0)
        else:
            stage_seconds = self.stage_eta(stage, agg, state, report)
        overall = stage_seconds
        for later in STAGE_ORDER[idx + 1:]:
            overall += self.stage_eta(later, agg, state, report)
        return {
            "current_stage": stage,
            "stage_seconds": stage_seconds,
            "overall_seconds": overall,
            "finish_local": (local_now() + timedelta(seconds=overall)).strftime("%Y-%m-%d %H:%M"),
            "rate": self.live_rate(stage, state, report),
            "quota": quota,
        }

    # ---------- health ----------
    def health(self, reports: list[dict], state: dict | None) -> dict:
        checks: list[dict] = []
        active = bool(state and state.get("pid_alive") and state.get("status") == "running")

        def add(cid: str, status: str, details: str = "", severity: str | None = None):
            checks.append({
                "id": cid,
                "status": status,
                "severity": severity or ("info" if status == "pass" else status),
                "details": details,
            })

        if not reports:
            add("selection", "fail", "no analysis-selection.json or ranking found")
        else:
            ids = [r["video_id"] for r in reports]
            add("selection.count", "pass" if len(ids) == 20 else "warn",
                f"{len(ids)} videos selected (expected 20)")
            add("selection.distinct", "pass" if len(ids) == len(set(ids)) else "fail",
                f"{len(set(ids))} distinct ids")

        for r in reports:
            vid = r["video_id"]
            if not r["media"]:
                add(f"{vid}.media", "warn", "original media file absent")
            if not r["inspect"]:
                add(f"{vid}.inspect", "warn", "inspection output absent")
            if not r["source_frames"]:
                add(f"{vid}.frames", "warn", "extraction not started")
                continue
            if r["manifest_frames"] != r["source_frames"]:
                add(f"{vid}.frames.count", "fail",
                    f"manifest {r['manifest_frames']} vs report {r['source_frames']}")
            else:
                add(f"{vid}.frames.count", "pass", f"{r['source_frames']} frames")
            if r["manifest_duplicates"]:
                add(f"{vid}.frames.duplicates", "fail",
                    f"{r['manifest_duplicates']} duplicate source frame ids")
            if not r["manifest_contiguous"]:
                add(f"{vid}.frames.contiguous", "fail", "source frame indexes are not 0..n-1")
            if r["canonical_duplicates"]:
                add(f"{vid}.canonical.duplicates", "fail",
                    f"{r['canonical_duplicates']} duplicate canonical ids")
            if not r["canonical_contiguous"]:
                add(f"{vid}.canonical.contiguous", "fail", "canonical indexes are not 0..n-1")
            if r["metrics_parse_errors"]:
                add(f"{vid}.metrics.parse", "fail",
                    f"{r['metrics_parse_errors']} malformed JSONL lines")
            if r["metrics_duplicates"]:
                add(f"{vid}.metrics.duplicates", "fail",
                    f"{r['metrics_duplicates']} duplicate frame ids")
            if r["metrics_done"] > r["source_frames"]:
                add(f"{vid}.metrics.overrun", "fail",
                    f"{r['metrics_done']} records for {r['source_frames']} frames")
            ckpt = r.get("metrics_checkpoint") or {}
            if ckpt and ckpt.get("next_index") is not None and ckpt.get("total") is not None:
                if int(ckpt["next_index"]) > int(ckpt["total"]):
                    add(f"{vid}.metrics.checkpoint", "fail",
                        f"next_index {ckpt['next_index']} > total {ckpt['total']}")
                elif ckpt.get("complete") and r["metrics_done"] < r["source_frames"]:
                    add(f"{vid}.metrics.checkpoint", "fail",
                        "checkpoint says complete but records are missing")
            if r["metrics_trailing_partial"]:
                add(f"{vid}.metrics.partial", "warn" if active else "fail",
                    "file ends with a partial line")
            if r["interp_parse_errors"]:
                add(f"{vid}.interp.parse", "fail",
                    f"{r['interp_parse_errors']} malformed JSONL lines")
            if r["interp_duplicates"]:
                add(f"{vid}.interp.duplicates", "fail",
                    f"{r['interp_duplicates']} duplicate frame ids")
            if r["interp_trailing_partial"]:
                add(f"{vid}.interp.partial", "warn" if active else "fail",
                    "file ends with a partial line")
            if r["metrics_complete"]:
                add(f"{vid}.metrics", "pass", f"{r['metrics_done']:,} frames")
            if r["interp_complete"]:
                add(f"{vid}.interp", "pass", f"{r['interp_done']:,} frames")
            if r["audio_complete"]:
                add(f"{vid}.audio", "pass", f"{r['audio_done']:,} intervals")
            if r["motion_complete"]:
                add(f"{vid}.motion", "pass", f"{r['motion_done']:,} pairs")
            if r["story_complete"]:
                add(f"{vid}.story", "pass", "structure complete")
            if r["sheets_complete"]:
                add(f"{vid}.sheets", "pass", f"{r['sheets_done']:,} positions")
            # Missing future audio is normal until audio_analyze starts. Only flag an
            # audio problem once that stage has actually produced a summary.
            audio_started = (self.r / "extracted-audio" / f"{vid}.audio-summary.json").exists()
            if r["audio_duplicates"]:
                add(f"{vid}.audio.duplicates", "fail",
                    f"{r['audio_duplicates']} duplicate canonical interval indexes")
            if r["audio_expected"] and audio_started:
                if r["audio_done"] > r["audio_expected"]:
                    add(f"{vid}.audio.overrun", "fail",
                        f"{r['audio_done']} intervals for {r['audio_expected']} expected")
                elif r["audio_done"] < r["audio_expected"]:
                    add(f"{vid}.audio.incomplete", "warn",
                        f"{r['audio_done']}/{r['audio_expected']} intervals")
            if r["motion_duplicates"]:
                add(f"{vid}.motion.duplicates", "fail",
                    f"{r['motion_duplicates']} duplicate pair ids")
            if r["motion_done"] > r["motion_expected"]:
                add(f"{vid}.motion.overrun", "fail",
                    f"{r['motion_done']} pairs for {r['motion_expected']} expected")
            if r["warnings"]:
                for warning in r["warnings"]:
                    if "parse" in warning or "duplicate" in warning or "checkpoint" in warning:
                        add(f"{vid}.warning", "fail", warning)

        # disk headroom
        try:
            free = shutil.disk_usage(self.root).free
            if free < 20 * 1024**3:
                add("disk.free", "fail", f"{free / 1024**3:.1f} GiB free")
            elif free < 50 * 1024**3:
                add("disk.free", "warn", f"{free / 1024**3:.1f} GiB free")
            else:
                add("disk.free", "pass", f"{free / 1024**3:.1f} GiB free")
        except OSError as exc:
            add("disk.free", "warn", str(exc))

        if state and state.get("stale"):
            add("runner.state", "warn", "pipeline-state.json says running but the process is gone")

        failures = [c for c in checks if c["status"] == "fail"]
        warnings = [c for c in checks if c["status"] == "warn"]
        return {
            "generated_at_utc": now_utc(),
            "healthy": not failures,
            "complete": all(r["complete"] for r in reports) and bool(reports),
            "active": active,
            "checks": checks,
            "checks_total": len(checks),
            "failures": failures,
            "warnings": warnings,
        }

    # ---------- rendering ----------
    def build(self) -> dict:
        videos = self.load_videos()
        reports = [self.video_report(v) for v in videos]
        agg = self.aggregate(reports)
        state = self.read_state()
        eta = self.eta(agg, state)
        health = self.health(reports, state)
        run_start = (parse_iso(state.get("run_started_at_utc")) if state
                     else read_run_start(self.logs / "run_all.log"))
        elapsed = None
        if run_start:
            elapsed = max((datetime.now(timezone.utc) - run_start.astimezone(timezone.utc)).total_seconds(), 0)
        return {
            "generated_at_utc": now_utc(),
            "state": state,
            "run_start_utc": run_start.isoformat() if run_start else None,
            "elapsed_seconds": elapsed,
            "aggregate": agg,
            "eta": eta,
            "quota": self.quota_state(agg),
            "health": health,
        }

    def current_summary(self, doc: dict) -> str:
        state = doc.get("state")
        agg = doc["aggregate"]
        eta = doc["eta"]
        if state and state.get("pid_alive") and state.get("status") == "running":
            vid = state.get("video_id") or "?"
            stage = state.get("stage") or "?"
            report = next((r for r in agg["videos"] if r["video_id"] == vid), None)
            done, total = self.current_units(stage, vid, report) if report else (0, 0)
            rate = eta.get("rate")
            rate_text = f"{rate:.2f}/s" if rate else "rate pending"
            return (f"{stage} | video {state.get('video_index', '?')}/{state.get('video_total', '?')} "
                    f"{vid} | {done:,.0f}/{total:,.0f} ({pct(done, total):.1f}%) | "
                    f"{rate_text} | ETA {fmt_duration(eta.get('stage_seconds'))}")
        if state and state.get("stale"):
            return f"STOPPED (stale state) | last stage {state.get('stage', '?')} {state.get('video_id', '')}"
        if state and state.get("status") in ("complete", "paused", "failed", "incomplete"):
            if state.get("status") == "paused" and doc.get("quota"):
                return f"PAUSED (quota) until {doc['quota']['paused_until_utc']}"
            return f"{state.get('status').upper()} | last stage {state.get('stage', '?')}"
        return "idle | no active runner state"

    def render_text(self, doc: dict) -> str:
        agg = doc["aggregate"]
        eta = doc["eta"]
        health = doc["health"]
        lines = [
            "RICKS CLIPS RESEARCH - PROGRESS",
            f"Generated: {doc['generated_at_utc']}",
            "",
            f"Run: {self.current_summary(doc)}",
            f"Overall: {agg['weighted_percent']:.1f}% weighted | "
            f"{agg['videos_complete']}/{agg['video_count']} videos fully complete",
            f"Videos done by stage: metrics {agg['metrics_videos_complete']}/{agg['video_count']} | "
            f"AI {agg['interp_videos_complete']}/{agg['video_count']} | "
            f"audio {agg['audio_videos_complete']}/{agg['video_count']} | "
            f"motion {agg['motion_videos_complete']}/{agg['video_count']}",
        ]
        if doc.get("elapsed_seconds") is not None:
            lines.append(f"Elapsed this run: {fmt_duration(doc['elapsed_seconds'])}")
        q = doc.get("quota")
        if q:
            days = q.get("api_days_after_reset")
            lines.append(
                f"Quota: {q['requests_per_day']} requests/day x {q['frames_per_request']} frames "
                f"= {q['frames_per_day']:,} frames/day; {q['remaining_frames']:,} AI frames left"
                + (f" (~{days:.1f} API-days after reset)" if days is not None else ""))
        lines += [
            f"ETA: {fmt_duration(eta.get('overall_seconds'))} | "
            f"estimated finish {eta.get('finish_local') or 'unknown'}",
            "",
            "STAGES",
            f"{'stage':<15} {'done':>12} {'total':>12} {'percent':>8}",
            "-" * 51,
        ]
        for row in agg["stage_rows"]:
            lines.append(f"{row['stage']:<15} {row['done']:>12,.0f} {row['total']:>12,.0f} "
                         f"{row['percent']:>7.1f}%")
        lines += [
            "",
            "VIDEOS",
            f"{'#':>2} {'video':<12} {'frames':>8} {'metrics':>15} {'AI':>15} "
            f"{'audio':>15} {'motion':>15} {'phase':<24}",
            "-" * 112,
        ]
        for r in agg["videos"]:
            lines.append(
                f"{str(r['rank'] or ''):>2} {r['video_id']:<12} {r['source_frames']:>8,} "
                f"{r['metrics_done']:>7,}/{r['source_frames']:<7,} "
                f"{r['interp_done']:>7,}/{r['source_frames']:<7,} "
                f"{r['audio_done']:>7,}/{r['audio_expected']:<7,} "
                f"{r['motion_done']:>7,}/{r['motion_expected']:<7,} "
                f"{r['phase']:<24}"
            )
        lines += [
            "",
            "HEALTH",
            f"status: {'healthy' if health['healthy'] else 'PROBLEMS'} | "
            f"complete: {'yes' if health['complete'] else 'no'} | "
            f"checks: {health['checks_total']} | failures: {len(health['failures'])} | "
            f"warnings: {len(health['warnings'])}",
        ]
        for check in health["failures"][:20]:
            lines.append(f"  FAIL {check['id']}: {check['details']}")
        for check in health["warnings"][:20]:
            lines.append(f"  WARN {check['id']}: {check['details']}")
        lines += [
            "",
            "FILES",
            f"  dashboard: {self.reports / 'progress.md'}",
            f"  machine:   {self.reports / 'progress.json'}",
            "",
            "Note: percentages are weighted by measured/estimated stage effort, not just",
            "elapsed time. ETA is an estimate and is recalculated from the live rate.",
        ]
        return "\n".join(lines)

    def render_markdown(self, doc: dict) -> str:
        agg = doc["aggregate"]
        eta = doc["eta"]
        health = doc["health"]
        lines = [
            "# Ricks Clips research progress",
            "",
            f"Generated: `{doc['generated_at_utc']}`",
            "",
            f"**Run:** {self.current_summary(doc)}",
            "",
            f"**Overall:** {agg['weighted_percent']:.1f}% weighted "
            f"({agg['videos_complete']}/{agg['video_count']} videos fully complete)",
            "",
            f"**Videos done by stage:** metrics {agg['metrics_videos_complete']}/{agg['video_count']}, "
            f"AI {agg['interp_videos_complete']}/{agg['video_count']}, "
            f"audio {agg['audio_videos_complete']}/{agg['video_count']}, "
            f"motion {agg['motion_videos_complete']}/{agg['video_count']}",
            "",
        ]
        if doc.get("elapsed_seconds") is not None:
            lines.append(f"**Elapsed this run:** {fmt_duration(doc['elapsed_seconds'])}")
        q = doc.get("quota")
        if q:
            days = q.get("api_days_after_reset")
            lines.append(
                f"**Quota:** {q['requests_per_day']} requests/day x {q['frames_per_request']} frames "
                f"= {q['frames_per_day']:,} frames/day; {q['remaining_frames']:,} AI frames left"
                + (f" (~{days:.1f} API-days after reset)" if days is not None else ""))
        lines += [
            f"**ETA:** {fmt_duration(eta.get('overall_seconds'))} "
            f"(estimated finish `{eta.get('finish_local') or 'unknown'}`)",
            "",
            "## Stage coverage",
            "",
            "| Stage | Done | Total | Percent |",
            "|---|---:|---:|---:|",
        ]
        for row in agg["stage_rows"]:
            lines.append(f"| {row['stage']} | {row['done']:,.0f} | {row['total']:,.0f} | "
                         f"{row['percent']:.1f}% |")
        lines += [
            "",
            "## Per video",
            "",
            "| # | Video | Frames | Metrics | AI | Audio | Motion | Phase |",
            "|---:|---|---:|---:|---:|---:|---:|---|",
        ]
        for r in agg["videos"]:
            lines.append(
                f"| {r['rank'] or ''} | `{r['video_id']}` | {r['source_frames']:,} | "
                f"{r['metrics_done']:,}/{r['source_frames']:,} | "
                f"{r['interp_done']:,}/{r['source_frames']:,} | "
                f"{r['audio_done']:,}/{r['audio_expected']:,} | "
                f"{r['motion_done']:,}/{r['motion_expected']:,} | {r['phase']} |"
            )
        lines += [
            "",
            "## Health",
            "",
            f"- Status: **{'healthy' if health['healthy'] else 'problems found'}**",
            f"- Complete: **{'yes' if health['complete'] else 'no'}**",
            f"- Checks: {health['checks_total']}",
            f"- Failures: {len(health['failures'])}",
            f"- Warnings: {len(health['warnings'])}",
            "",
        ]
        if health["failures"]:
            lines += ["### Failures", ""]
            for check in health["failures"][:50]:
                lines.append(f"- `{check['id']}`: {check['details']}")
            lines.append("")
        if health["warnings"]:
            lines += ["### Warnings", ""]
            for check in health["warnings"][:50]:
                lines.append(f"- `{check['id']}`: {check['details']}")
            lines.append("")
        lines += [
            "## Notes",
            "",
            "- This report is read-only; it never changes research data.",
            "- A partial last JSONL line is treated as a writer-in-progress warning, not corruption.",
            "- ETA uses the live rate for the current stage and conservative measured rates for later stages.",
            "",
        ]
        return "\n".join(lines)

    def write_reports(self, doc: dict) -> None:
        self.reports.mkdir(parents=True, exist_ok=True)
        payload = {
            "report_version": "1.0.0",
            "generated_at_utc": doc["generated_at_utc"],
            "state": doc.get("state"),
            "run_start_utc": doc.get("run_start_utc"),
            "elapsed_seconds": doc.get("elapsed_seconds"),
            "aggregate": doc["aggregate"],
            "eta": doc["eta"],
            "health": {
                "healthy": doc["health"]["healthy"],
                "complete": doc["health"]["complete"],
                "active": doc["health"]["active"],
                "checks_total": doc["health"]["checks_total"],
                "failures": doc["health"]["failures"],
                "warnings": doc["health"]["warnings"],
            },
        }
        tmp_json = self.reports / "progress.json.tmp"
        tmp_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_json, self.reports / "progress.json")
        tmp_md = self.reports / "progress.md.tmp"
        tmp_md.write_text(self.render_markdown(doc), encoding="utf-8")
        os.replace(tmp_md, self.reports / "progress.md")


def print_health(health: dict, as_json: bool) -> int:
    if as_json:
        print(json.dumps(health, indent=2))
    else:
        print(f"HEALTH: {'healthy' if health['healthy'] else 'PROBLEMS'} | "
              f"complete: {'yes' if health['complete'] else 'no'} | "
              f"checks={health['checks_total']} failures={len(health['failures'])} "
              f"warnings={len(health['warnings'])}")
        for check in health["failures"]:
            print(f"  FAIL {check['id']}: {check['details']}")
        for check in health["warnings"][:30]:
            print(f"  WARN {check['id']}: {check['details']}")
    return 0 if health["healthy"] else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Detailed research progress dashboard")
    ap.add_argument("--root", type=Path, default=PROJECT_ROOT)
    ap.add_argument("--json", action="store_true", help="print the full report as JSON")
    ap.add_argument("--write", action="store_true", help="write reports/progress.md and .json")
    ap.add_argument("--no-write", action="store_true", help="do not write report files")
    ap.add_argument("--watch", action="store_true", help="refresh continuously")
    ap.add_argument("--interval", type=int, default=30, help="watch refresh seconds")
    ap.add_argument("--health", action="store_true", help="run structural health checks")
    ap.add_argument("--quiet", action="store_true", help="watch mode: no console output")
    args = ap.parse_args()

    reader = ProgressReader(args.root)
    if args.health:
        doc = reader.build()
        health = doc["health"]
        reader.reports.mkdir(parents=True, exist_ok=True)
        (reader.reports / "health-report.json").write_text(
            json.dumps(health, indent=2), encoding="utf-8")
        return print_health(health, args.json)

    if args.watch:
        try:
            while True:
                doc = reader.build()
                if not args.no_write:
                    reader.write_reports(doc)
                if not args.quiet:
                    print(f"[{local_now().strftime('%H:%M:%S')}] "
                          f"{reader.current_summary(doc)} | "
                          f"overall {doc['aggregate']['weighted_percent']:.1f}% | "
                          f"finish {doc['eta'].get('finish_local') or 'unknown'}")
                    sys.stdout.flush()
                time.sleep(max(5, args.interval))
        except KeyboardInterrupt:
            return 0

    doc = reader.build()
    if not args.no_write:
        reader.write_reports(doc)
    if args.json:
        print(json.dumps({
            "generated_at_utc": doc["generated_at_utc"],
            "state": doc["state"],
            "aggregate": doc["aggregate"],
            "eta": doc["eta"],
            "health": doc["health"],
        }, indent=2))
    else:
        print(reader.render_text(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
