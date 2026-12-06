#!/usr/bin/env python
"""Pipeline driver for the Ricks Clips research project.

Runs stages in the required order, one video at a time, with a single decode stream.
It does not parallelise decoders: this machine has 2 physical cores and the brief forbids
running multiple heavy decoders without benchmarking.

Every stage is idempotent and resumable, so the driver can be interrupted and re-run.

Usage:
  python run_pipeline.py --stage all                 # everything, in order
  python run_pipeline.py --stage frames --video ID
  python run_pipeline.py --stage metrics
  python run_pipeline.py --status
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
# Windows venv layout is .venv/Scripts/python.exe; POSIX is .venv/bin/python. Fall back to
# the interpreter running this driver if the expected venv path is absent (e.g. a cloud VM).
_VENV_PY = PROJECT_ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
PY = str(_VENV_PY if _VENV_PY.exists() else Path(sys.executable))
TOOLS = PROJECT_ROOT / "tools"
LOGS = PROJECT_ROOT / "logs"
R = PROJECT_ROOT / "research"
STATE = LOGS / "pipeline-state.json"

PER_VIDEO_STAGES = [
    "inspect", "frames", "audio_extract", "sheets",
    "metrics", "interpret", "audio_analyze", "motion", "story",
]
GLOBAL_STAGES = ["cross", "master", "reports", "validate"]
STAGE_ORDER = PER_VIDEO_STAGES + GLOBAL_STAGES

# Hard ceiling per stage so a wedged decoder or provider can never run forever.
STAGE_TIMEOUTS = {
    "inspect": 1800,
    "frames": 4 * 3600,
    "audio_extract": 1800,
    "sheets": 1800,
    "metrics": 6 * 3600,
    "interpret": 6 * 3600,
    "audio_analyze": 1800,
    "motion": 3 * 3600,
    "story": 1800,
    "cross": 3600,
    "master": 6 * 3600,
    "reports": 3600,
    "validate": 3600,
}


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


LOCK_NAME = "run.lock"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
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


def acquire_run_lock() -> bool:
    """Refuse a second pipeline run. A stale lock from a dead pid is replaced."""
    LOGS.mkdir(parents=True, exist_ok=True)
    lock = LOGS / LOCK_NAME
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                other = int(lock.read_text(encoding="utf-8").strip() or "0")
            except (OSError, ValueError):
                other = 0
            if other and other != os.getpid() and _pid_alive(other):
                print(f"ERROR: another pipeline run is active (pid {other}).")
                print(f"       lock file: {lock}")
                print("       Wait for it to finish, or stop it, then retry.")
                return False
            try:
                lock.unlink()
            except OSError:
                return False
            continue
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
            atexit.register(release_run_lock)
            return True
    return False


def release_run_lock() -> None:
    lock = LOGS / LOCK_NAME
    try:
        if lock.exists() and lock.read_text(encoding="utf-8").strip() == str(os.getpid()):
            lock.unlink()
    except OSError:
        pass


def _atomic_json(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def set_state(**fields) -> None:
    """Publish a small, atomically written state file for progress.py."""
    state: dict = {}
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state = {}
    state.update(fields)
    state["updated_at_utc"] = now_utc()
    try:
        _atomic_json(STATE, state)
    except OSError:
        # Progress reporting must never take down the research run.
        pass


def count_lines(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            return sum(1 for line in fh if line.strip())
    except OSError:
        return 0


def stage_units(stage: str, vid: str) -> int:
    """Units already present when a stage starts, used for a live rate/ETA."""
    fdir = R / "extracted-frames" / vid
    if stage == "metrics":
        return count_lines(R / "frame-metrics" / f"{vid}.metrics.jsonl")
    if stage == "interpret":
        return count_lines(R / "frame-interpretations" / f"{vid}.interpretations.jsonl")
    if stage == "audio_analyze":
        return count_lines(R / "extracted-audio" / f"{vid}.intervals.jsonl")
    if stage == "motion":
        return count_lines(R / "motion-analysis" / f"{vid}.pairs.jsonl")
    if stage == "frames":
        return count_lines(fdir / "frames.manifest.jsonl")
    if stage == "sheets":
        return count_lines(fdir / "canonical-timeline.jsonl")
    return 0


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill a child and its descendants, including any ffmpeg it started."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=30)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run(args: list[str], log_name: str, timeout: int = 4 * 3600) -> tuple[int, float]:
    """Run one stage and stream its output live.

    The old implementation captured stdout until the child exited, which made long
    stages look frozen. This version writes and prints each line as it arrives, so the
    PowerShell window shows frame/pair/batch progress in real time. The full transcript
    still goes to the stage log.
    """
    t0 = time.time()
    LOGS.mkdir(exist_ok=True)
    log = LOGS / log_name
    timed_out = {"value": False}

    with log.open("a", encoding="utf-8") as fh:
        fh.write(f"\n=== {now_utc()} {' '.join(args)}\n")
        fh.flush()
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.Popen(
            [PY, "-u"] + args,
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )

        def on_timeout() -> None:
            timed_out["value"] = True
            _kill_tree(proc)

        timer = threading.Timer(timeout, on_timeout)
        timer.daemon = True
        timer.start()
        rc = -1
        try:
            set_state(child_pid=proc.pid)
            if proc.stdout is not None:
                for line in proc.stdout:
                    fh.write(line)
                    fh.flush()
                    clean = line.rstrip("\r\n")
                    print(clean)
                    if clean:
                        set_state(last_line=clean[:500], last_line_at_utc=now_utc())
            rc = proc.wait()
        finally:
            timer.cancel()
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if proc.poll() is None:
                _kill_tree(proc)
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    pass

        if timed_out["value"]:
            message = f"=== TIMEOUT after {timeout}s; command killed ==="
            fh.write(message + "\n")
            fh.flush()
            print(message)
            rc = -9
    return rc, time.time() - t0


def video_ids() -> list[str]:
    sel = R / "selected-videos" / "analysis-selection.json"
    p = sel if sel.exists() else R / "selected-videos" / "top20-ranking.json"
    if not p.exists():
        print("no ranking yet; run Stage 3 first")
        sys.exit(2)
    doc = json.loads(p.read_text(encoding="utf-8"))
    ids = [e["video_id"] for e in doc.get("ranking", [])]
    avail = R / "selected-videos" / "media-availability.json"
    if avail.exists():
        a = json.loads(avail.read_text(encoding="utf-8"))
        for vid, info in (a.get("videos") or {}).items():
            if info.get("available") is False and vid in ids:
                ids.remove(vid)
                print(f"[skip] {vid} unavailable: {str(info.get('reason', ''))[:100]}")
    return ids


def stage_commands(stage: str, vid: str) -> list[list[str]]:
    t = lambda *a: [str(TOOLS / a[0] / a[1]), *a[2:]]  # noqa: E731
    return {
        "inspect": [t("video-inspection", "inspect_media.py", "--only", vid)],
        "frames": [t("frame-extraction", "extract_frames.py", "--only", vid)],
        "audio_extract": [t("audio-analysis", "extract_audio.py", "--only", vid)],
        "sheets": [t("contact-sheets", "make_sheets.py", "--video", vid)],
        "metrics": [t("computer-vision", "analyze_frames.py", "--video", vid)],
        "interpret": [t("ai-frame-analysis", "interpret_frames.py", "--video", vid)],
        "audio_analyze": [t("audio-analysis", "analyze_audio.py", "--only", vid)],
        "motion": [t("motion-analysis", "analyze_motion.py", "--video", vid)],
        "story": [t("storytelling-analysis", "segment_story.py", "--video", vid)],
    }[stage]


def run_global(stage: str) -> int:
    rc = 0
    if stage == "cross":
        rc, _ = run(["tools/json-builder/cross_video.py"], "stage11-cross.log")
    elif stage == "master":
        rc, _ = run(["tools/json-builder/build_master.py"], "stage12-master.log")
    elif stage == "reports":
        rc, _ = run(["tools/json-builder/build_video_reports.py"], "stage12b-reports.log")
    elif stage == "validate":
        rc, _ = run(["tools/quality-control/validate.py"], "stage13-validate.log")
    elif stage == "ranking":
        for s in ("flat", "detail", "build"):
            rc, _ = run([f"tools/channel-inventory/inventory.py", s], "stage3-inventory.log")
            if rc != 0:
                break
    return rc


def _run_progress_tool(health: bool = False) -> int:
    cmd = [PY, str(TOOLS / "quality-control" / "progress.py")]
    if health:
        cmd.append("--health")
    return subprocess.call(cmd, cwd=str(PROJECT_ROOT))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", default="all",
                    choices=["all", "ranking", *STAGE_ORDER,
                             "status", "progress", "health"])
    ap.add_argument("--video", nargs="*")
    args = ap.parse_args()

    if args.stage == "progress":
        sys.exit(_run_progress_tool())
    if args.stage == "health":
        sys.exit(_run_progress_tool(health=True))

    if args.stage == "status":
        p = R / "selected-videos" / "top20-ranking.json"
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            print(f"ranking: {d.get('selected_count')} videos, generated {d.get('generated_at_utc')}")
        for vid in (args.video or (video_ids() if p.exists() else [])):
            states = {
                "frames": (R / "extracted-frames" / vid / "extraction-report.json").exists(),
                "metrics": (R / "frame-metrics" / f"{vid}.metrics.jsonl").exists(),
                "interp": (R / "frame-interpretations" / f"{vid}.interpretations.jsonl").exists(),
                "audio": (R / "extracted-audio" / f"{vid}.intervals.jsonl").exists(),
                "motion": (R / "motion-analysis" / f"{vid}.pairs.jsonl").exists(),
                "story": (R / "storytelling" / f"{vid}.structure.json").exists(),
            }
            print(f"{vid}: " + " ".join(f"{k}={'y' if v else 'n'}" for k, v in states.items()))
        return

    if not acquire_run_lock():
        sys.exit(4)

    if args.stage == "ranking":
        set_state(status="running", pid=os.getpid(), run_started_at_utc=now_utc(),
                  stage="ranking", video_id=None, child_pid=None)
        rc = run_global("ranking")
        set_state(status="complete" if rc == 0 else "failed", stage="ranking",
                  finished_at_utc=now_utc(), child_pid=None,
                  error=None if rc == 0 else f"rc={rc}")
        sys.exit(rc)

    if args.stage in ("cross", "master", "reports", "validate"):
        set_state(status="running", pid=os.getpid(), run_started_at_utc=now_utc(),
                  stage=args.stage, stage_index=STAGE_ORDER.index(args.stage) + 1,
                  stage_total=len(STAGE_ORDER), video_id=None, child_pid=None)
        rc = run_global(args.stage)
        set_state(status="complete" if rc == 0 else ("incomplete" if rc == 3 else "failed"),
                  stage=args.stage, finished_at_utc=now_utc(), child_pid=None,
                  error=None if rc == 0 else f"rc={rc}")
        sys.exit(rc)

    vids = args.video or video_ids()
    stages = PER_VIDEO_STAGES if args.stage == "all" else [args.stage]
    failures = []
    set_state(status="running", pid=os.getpid(), run_started_at_utc=now_utc(),
              stage=None, stage_index=None, stage_total=len(stages),
              video_id=None, video_index=None, video_total=len(vids),
              child_pid=None, error=None)
    try:
        for i, vid in enumerate(vids, 1):
            print(f"[{i}/{len(vids)}] {vid}")
            for si, st in enumerate(stages, 1):
                set_state(
                    status="running",
                    pid=os.getpid(),
                    stage=st,
                    stage_index=si,
                    stage_total=len(stages),
                    video_id=vid,
                    video_index=i,
                    video_total=len(vids),
                    video_started_at_utc=now_utc(),
                    video_started_epoch=time.time(),
                    video_start_units=stage_units(st, vid),
                    last_line=None,
                    error=None,
                )
                for cmd in stage_commands(st, vid):
                    rc, secs = run(cmd, f"{st}.log", timeout=STAGE_TIMEOUTS.get(st, 4 * 3600))
                    print(f"  {st:14s} rc={rc} {secs:6.0f}s")
                    if rc == 3:
                        print("\nQUOTA PAUSE: provider asked us to wait. "
                              "Completed work is saved. Re-run later; it resumes.")
                        set_state(status="paused", stage=st, video_id=vid,
                                  finished_at_utc=now_utc(), child_pid=None,
                                  error="provider quota pause (rc=3)")
                        sys.exit(3)
                    if rc != 0:
                        failures.append((vid, st, rc))
                        set_state(status="failed", stage=st, video_id=vid,
                                  finished_at_utc=now_utc(), child_pid=None,
                                  error=f"rc={rc}")
                        break
                if failures:
                    break
            if failures:
                break
    except Exception as exc:
        set_state(status="failed", finished_at_utc=now_utc(), child_pid=None,
                  error=f"{type(exc).__name__}: {exc}")
        raise

    if failures:
        print("\nFAILURES:")
        for f in failures:
            print("  ", f)
        sys.exit(1)
    set_state(status="complete", stage=stages[-1], video_id=None, video_index=None,
              finished_at_utc=now_utc(), child_pid=None, error=None)
    print("pipeline stages completed without error")


if __name__ == "__main__":
    main()
