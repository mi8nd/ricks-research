#!/usr/bin/env python
"""Overnight runner: resume the AI stage when its daily quota resets, then finish.

Waiting is purely local. While a quota marker is active this process makes **zero**
network requests: it reads `research/frame-interpretations/QUOTA_EXHAUSTED.json`, sleeps
until `retry_after_utc`, and only then launches `run_all.ps1 -From interpret`. A fresh
429 writes a new marker, the stage exits, and the cycle repeats. Completed frames are
never re-sent. After the AI stage completes, the same command continues the offline
stages (story, cross, master, validate).

Stop cleanly at any time: create `logs/overnight.stop`.

Usage:
  python tools/quality-control/overnight.py             # wait, resume, repeat
  python tools/quality-control/overnight.py --dry-run   # print the plan, change nothing
  python tools/quality-control/overnight.py --max-cycles 8
"""

from __future__ import annotations

import argparse
import ctypes
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from progress import parse_iso, pid_alive  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOGS = PROJECT_ROOT / "logs"
MARKER = PROJECT_ROOT / "research" / "frame-interpretations" / "QUOTA_EXHAUSTED.json"
STATE = LOGS / "pipeline-state.json"
LOCK = LOGS / "run.lock"
STOP = LOGS / "overnight.stop"
RUN_COMMAND = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
               "-File", str(PROJECT_ROOT / "run_all.ps1"), "-From", "interpret"]

WAKE_BUFFER_S = 60      # sleep a little past the provider's claimed reset
POLL_S = 60             # granularity of long sleeps / stop-file checks
BACKOFF_S = 600         # wait after a non-quota failure before retrying
MAX_ATTEMPTS = 3        # non-quota failures per cycle before giving up
MAX_CYCLES_DEFAULT = 8  # quota-pause cycles (days) before giving up

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Logger:
    def __init__(self, path: Path | None):
        self.path = path

    def __call__(self, message: str) -> None:
        line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}"
        print(line, flush=True)
        if self.path is not None:
            try:
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass


# ---------- pure decision logic ----------

def read_marker(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def marker_wake_epoch(marker: dict | None, now_epoch: float | None = None) -> float | None:
    """Epoch second when the quota resets, or None if there is no active pause."""
    if not marker:
        return None
    until = parse_iso(marker.get("retry_after_utc"))
    if until is None:
        return None
    wake = until.timestamp()
    now = time.time() if now_epoch is None else now_epoch
    return wake if wake > now else None


def decide(rc: int, has_fresh_marker: bool, attempts: int,
           max_attempts: int = MAX_ATTEMPTS) -> tuple[str, str]:
    """Map a run_all exit code to the next action.

    Actions: done | sleep_marker | backoff | give_up.
    """
    if rc == 0:
        return "done", "run_all completed successfully"
    if attempts >= max_attempts:
        return "give_up", f"{attempts} failed attempts this cycle"
    if rc in (2, 3) and has_fresh_marker:
        return "sleep_marker", (f"rc={rc}: daily quota exhausted; sleeping to the recorded reset")
    if rc == 3:
        return "give_up", "rc=3 without a quota marker: validation says data is incomplete"
    if rc == 4:
        return "backoff", "rc=4: another pipeline run holds the lock; waiting"
    return "backoff", f"rc={rc}: transient failure; backing off"


def pipeline_active(state: dict | None, lock_path: Path) -> bool:
    """True while another pipeline run could still be writing."""
    lock_pid = None
    try:
        lock_pid = int(lock_path.read_text(encoding="utf-8").strip() or "0")
    except (OSError, ValueError):
        lock_pid = None
    if lock_pid is not None and pid_alive(lock_pid):
        return True
    if not state or state.get("status") != "running":
        return False
    return pid_alive(state.get("pid"))


def sleep_until(target_epoch: float, stop_path: Path | None = None,
                poll_s: int = POLL_S) -> bool:
    """Sleep in chunks; return False if the stop file appeared."""
    while True:
        if stop_path is not None and stop_path.exists():
            return False
        remaining = target_epoch - time.time()
        if remaining <= 0:
            return True
        time.sleep(min(remaining, poll_s))


# ---------- side effects ----------

def keep_awake(on: bool) -> None:
    """Ask Windows not to sleep while the runner works (no display requirement)."""
    try:
        flags = _ES_CONTINUOUS | (_ES_SYSTEM_REQUIRED if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def on_battery() -> bool | None:
    try:
        class POWER_STATUS(ctypes.Structure):
            _fields_ = [("ACLineStatus", ctypes.c_byte),
                        ("BatteryFlag", ctypes.c_byte),
                        ("BatteryLifePercent", ctypes.c_byte),
                        ("Reserved1", ctypes.c_byte),
                        ("BatteryLifeTime", ctypes.c_ulong),
                        ("BatteryFullLifeTime", ctypes.c_ulong)]

        ps = POWER_STATUS()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(ps)):
            if ps.ACLineStatus == 0:
                return True
            if ps.ACLineStatus == 1:
                return False
    except Exception:
        pass
    return None


def launch_run(log: Logger) -> int:
    log("launching: " + " ".join(RUN_COMMAND))
    return subprocess.call(RUN_COMMAND, cwd=str(PROJECT_ROOT))


def wait_for_idle(log: Logger, stop_path: Path) -> bool:
    announced = False
    while True:
        if stop_path.exists():
            return False
        state = None
        try:
            state = json.loads(STATE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state = None
        if not pipeline_active(state, LOCK):
            return True
        if not announced:
            log("a pipeline run is active; waiting for it to finish "
                "(local polling only, no network)")
            announced = True
        time.sleep(POLL_S)


def describe_plan(dry: bool = False) -> str:
    lines = []
    state = None
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state = None
    active = pipeline_active(state, LOCK)
    lines.append(f"active pipeline run: {'YES - will wait' if active else 'no'}")
    marker = read_marker(MARKER)
    wake = marker_wake_epoch(marker)
    if wake:
        until = datetime.fromtimestamp(wake).strftime("%Y-%m-%d %H:%M:%S local")
        lines.append(f"quota pause active: resumes after {until}")
    else:
        lines.append("quota pause active: no (would launch immediately)")
    lines.append("planned command: " + " ".join(RUN_COMMAND))
    lines.append(f"max quota cycles: {MAX_CYCLES_DEFAULT}, backoff {BACKOFF_S}s x{MAX_ATTEMPTS}")
    lines.append("while paused: zero network requests (local sleep only)")
    lines.append("stop file: " + str(STOP))
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Resume the AI stage when its daily quota resets.")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and exit")
    ap.add_argument("--max-cycles", type=int, default=MAX_CYCLES_DEFAULT,
                    help=f"quota-pause cycles before giving up (default {MAX_CYCLES_DEFAULT})")
    args = ap.parse_args()

    if args.dry_run:
        print("OVERNIGHT RUNNER - PLAN (dry run, nothing will be launched)")
        print(describe_plan())
        return 0

    log = Logger(LOGS / "overnight.log")
    log(f"=== overnight runner start ===")
    battery = on_battery()
    if battery:
        log("WARNING: running on battery; plug in, or Windows may sleep and pause the work")
    max_cycles = max(1, int(args.max_cycles))

    keep_awake(True)
    try:
        if not wait_for_idle(log, STOP):
            log("stop file detected while waiting; exiting cleanly")
            return 0

        cycles = 0
        attempts = 0
        while cycles < max_cycles:
            if STOP.exists():
                log("stop file detected; exiting cleanly")
                return 0
            wake = marker_wake_epoch(read_marker(MARKER))
            if wake is not None:
                until = datetime.fromtimestamp(wake + WAKE_BUFFER_S).strftime("%Y-%m-%d %H:%M:%S")
                log(f"quota marker active; sleeping locally until {until} (no network requests)")
                if not sleep_until(wake + WAKE_BUFFER_S, STOP):
                    log("stop file detected during quota wait; exiting cleanly")
                    return 0
                continue

            rc = launch_run(log)
            marker = read_marker(MARKER)
            fresh = marker_wake_epoch(marker) is not None
            action, reason = decide(rc, fresh, attempts)
            log(f"run_all exited rc={rc} -> {action}: {reason}")

            if action == "done":
                log("ALL STAGES COMPLETE")
                return 0
            if action == "sleep_marker":
                cycles += 1
                attempts = 0
                wake = marker_wake_epoch(marker)
                if wake is None:
                    continue
                until = datetime.fromtimestamp(wake + WAKE_BUFFER_S).strftime("%Y-%m-%d %H:%M:%S")
                log(f"cycle {cycles}/{max_cycles}: sleeping until {until}")
                if not sleep_until(wake + WAKE_BUFFER_S, STOP):
                    log("stop file detected during quota wait; exiting cleanly")
                    return 0
                continue
            if action == "backoff":
                attempts += 1
                target = time.time() + BACKOFF_S
                log(f"backoff {BACKOFF_S}s (attempt {attempts}/{MAX_ATTEMPTS})")
                if not sleep_until(target, STOP):
                    log("stop file detected during backoff; exiting cleanly")
                    return 0
                continue
            # give_up
            log("giving up; research data is saved and resumable - re-run when ready")
            return 2

        log(f"max cycles ({max_cycles}) reached; stopping. Data is saved and resumable.")
        return 3
    finally:
        keep_awake(False)


if __name__ == "__main__":
    sys.exit(main())
