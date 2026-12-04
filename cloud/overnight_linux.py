#!/usr/bin/env python
"""Linux/cloud overnight runner for the Ricks Clips research pipeline.

This is the POSIX counterpart of ``tools/quality-control/overnight.py``. It does the
same job without PowerShell, ``run_all.ps1``, ``ctypes.windll`` or a Windows venv:

  1. wait for any active pipeline run to finish (local polling only);
  2. if a quota marker is still in the future, sleep locally (ZERO network calls)
     until the recorded reset plus a small buffer;
  3. run ``tools/run_pipeline.py --stage interpret`` (resumable by frame id);
  4. on a fresh 429 marker, sleep to the next reset and repeat;
  5. once interpret is complete, run story -> cross -> master -> validate.

Stop cleanly at any time with ``touch logs/overnight.stop``.

Usage (on the VM, from the project root):
  python3 cloud/overnight_linux.py                 # wait, resume, repeat
  python3 cloud/overnight_linux.py --dry-run       # print the plan, change nothing
  python3 cloud/overnight_linux.py --once          # one interpret attempt, no waiting
  nohup python3 cloud/overnight_linux.py >> logs/overnight.log 2>&1 &
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Real runs must never be redirected to a fixture tree.
os.environ.pop("RESEARCH_DATA_ROOT", None)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LOGS = PROJECT_ROOT / "logs"
R = PROJECT_ROOT / "research"
MARKER = R / "frame-interpretations" / "QUOTA_EXHAUSTED.json"
STATE = LOGS / "pipeline-state.json"
LOCK = LOGS / "run.lock"
STOP = LOGS / "overnight.stop"
DRIVER = PROJECT_ROOT / "tools" / "run_pipeline.py"
PY = str(Path(sys.executable))

WAKE_BUFFER_S = 60      # sleep a little past the provider's claimed reset
POLL_S = 60             # granularity of long sleeps / stop-file checks
BACKOFF_S = 600         # wait after a non-quota failure before retrying
MAX_ATTEMPTS = 3        # non-quota failures per cycle before giving up
MAX_CYCLES_DEFAULT = 8  # quota-pause cycles (days) before giving up

_stop = {"flag": False}


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(message: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    print(line, flush=True)
    try:
        LOGS.mkdir(exist_ok=True)
        with (LOGS / "overnight.log").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


# ---------- pure decision logic ----------

def parse_iso(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def read_marker() -> dict | None:
    try:
        value = json.loads(MARKER.read_text(encoding="utf-8"))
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


def pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def pipeline_active(state: dict | None) -> bool:
    """True while another pipeline run could still be writing."""
    lock_pid = None
    try:
        lock_pid = int(LOCK.read_text(encoding="utf-8").strip() or "0")
    except (OSError, ValueError):
        lock_pid = None
    if lock_pid is not None and pid_alive(lock_pid):
        return True
    if not state or state.get("status") != "running":
        return False
    return pid_alive(state.get("pid"))


def decide(rc: int, has_fresh_marker: bool, attempts: int,
           max_attempts: int = MAX_ATTEMPTS) -> tuple[str, str]:
    """Map a run_pipeline exit code to: done | sleep_marker | backoff | give_up."""
    if rc == 0:
        return "done", "interpret completed"
    if attempts >= max_attempts:
        return "give_up", f"{attempts} failed attempts this cycle"
    if rc in (2, 3) and has_fresh_marker:
        return "sleep_marker", "rc=%d: daily quota exhausted; sleeping to the recorded reset" % rc
    if rc == 3:
        return "give_up", "rc=3 without a quota marker: data incomplete"
    if rc == 4:
        return "backoff", "rc=4: another pipeline run holds the lock; waiting"
    return "backoff", f"rc={rc}: transient failure; backing off"


def sleep_until(target_epoch: float) -> bool:
    """Sleep in chunks; return False if the stop file appeared or SIGTERM was seen."""
    while True:
        if _stop["flag"] or STOP.exists():
            return False
        remaining = target_epoch - time.time()
        if remaining <= 0:
            return True
        time.sleep(min(remaining, POLL_S))


def read_state() -> dict | None:
    try:
        value = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


# ---------- side effects ----------

def run_stage(stage: str) -> int:
    cmd = [PY, "-u", str(DRIVER), "--stage", stage]
    log("launching: " + " ".join(cmd))
    return subprocess.call(cmd, cwd=str(PROJECT_ROOT))


def wait_for_idle() -> bool:
    announced = False
    while True:
        if _stop["flag"] or STOP.exists():
            return False
        if not pipeline_active(read_state()):
            return True
        if not announced:
            log("a pipeline run is active; waiting for it to finish (local polling only)")
            announced = True
        time.sleep(POLL_S)


def expected_videos() -> list[str]:
    try:
        doc = json.loads((PROJECT_ROOT / "cloud" / "expected-frames.json").read_text(encoding="utf-8"))
        return [v["video_id"] for v in doc.get("videos", [])]
    except (OSError, json.JSONDecodeError, KeyError):
        return []


def frames_ready() -> bool:
    vids = expected_videos()
    if not vids:
        return False
    base = R / "extracted-frames"
    return all((base / v / "extraction-report.json").exists() for v in vids)


def prepare_frames() -> bool:
    """Extract frames on the VM if needed, then prove the decode matches the original."""
    if not frames_ready():
        log("frames not extracted yet; running the frames stage (this can take ~1 hour)")
        if run_stage("frames") != 0:
            log("frames stage failed")
            return False
    verify = PROJECT_ROOT / "cloud" / "verify_frames.py"
    rc = subprocess.call([PY, str(verify)], cwd=str(PROJECT_ROOT))
    if rc != 0:
        log("frame verification FAILED; refusing to interpret mismatched frames")
        return False
    log("frame verification passed")
    return True


def describe_plan() -> str:
    state = read_state()
    active = pipeline_active(state)
    lines = [f"active pipeline run: {'YES - will wait' if active else 'no'}"]
    wake = marker_wake_epoch(read_marker())
    if wake:
        until = datetime.fromtimestamp(wake).strftime("%Y-%m-%d %H:%M:%S local")
        lines.append(f"quota pause active: resumes after {until}")
    else:
        lines.append("quota pause active: no (would launch immediately)")
    lines.append("planned command: " + " ".join([PY, "-u", str(DRIVER), "--stage", "interpret"]))
    lines.append(f"max quota cycles: {MAX_CYCLES_DEFAULT}, backoff {BACKOFF_S}s x{MAX_ATTEMPTS}")
    lines.append("while paused: zero network requests (local sleep only)")
    lines.append("stop file: " + str(STOP))
    return "\n".join(lines)


def _on_signal(signum, _frame):
    _stop["flag"] = True
    log(f"signal {signum} received; will stop at the next safe point")


def main() -> int:
    ap = argparse.ArgumentParser(description="Resume the AI stage on Linux when quota resets.")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and exit")
    ap.add_argument("--once", action="store_true",
                    help="one interpret attempt with no waiting, then the downstream stages")
    ap.add_argument("--prepare", action="store_true",
                    help="extract frames if needed and verify them before interpreting")
    ap.add_argument("--max-cycles", type=int, default=MAX_CYCLES_DEFAULT,
                    help=f"quota-pause cycles before giving up (default {MAX_CYCLES_DEFAULT})")
    args = ap.parse_args()

    if args.dry_run:
        print("OVERNIGHT RUNNER (linux) - PLAN (dry run, nothing launched)")
        print(describe_plan())
        return 0

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    log("=== overnight runner start (linux) ===")
    if not wait_for_idle():
        log("stop requested while waiting; exiting cleanly")
        return 0

    if args.prepare:
        if not prepare_frames():
            return 2

    max_cycles = max(1, int(args.max_cycles))
    cycles = 0
    attempts = 0
    if args.once:
        rc = run_stage("interpret")
        log(f"interpret exited rc={rc} (--once: no waiting)")
        if rc != 0:
            log("interpret did not complete; skipping downstream stages (--once)")
            return rc
    else:
        while cycles < max_cycles:
            if _stop["flag"] or STOP.exists():
                log("stop requested; exiting cleanly")
                return 0
            wake = marker_wake_epoch(read_marker())
            if wake is not None:
                until = datetime.fromtimestamp(wake + WAKE_BUFFER_S).strftime("%Y-%m-%d %H:%M:%S")
                log(f"quota marker active; sleeping locally until {until} (no network requests)")
                if not sleep_until(wake + WAKE_BUFFER_S):
                    log("stop requested during quota wait; exiting cleanly")
                    return 0
                continue

            rc = run_stage("interpret")
            fresh = marker_wake_epoch(read_marker()) is not None
            action, reason = decide(rc, fresh, attempts)
            log(f"interpret exited rc={rc} -> {action}: {reason}")

            if action == "done":
                break
            if action == "sleep_marker":
                cycles += 1
                attempts = 0
                wake = marker_wake_epoch(read_marker())
                if wake is None:
                    continue
                until = datetime.fromtimestamp(wake + WAKE_BUFFER_S).strftime("%Y-%m-%d %H:%M:%S")
                log(f"cycle {cycles}/{max_cycles}: sleeping until {until}")
                if not sleep_until(wake + WAKE_BUFFER_S):
                    log("stop requested during quota wait; exiting cleanly")
                    return 0
                continue
            if action == "backoff":
                attempts += 1
                log(f"backoff {BACKOFF_S}s (attempt {attempts}/{MAX_ATTEMPTS})")
                if not sleep_until(time.time() + BACKOFF_S):
                    log("stop requested during backoff; exiting cleanly")
                    return 0
                continue
            log("giving up; research data is saved and resumable")
            return 2
        else:
            log(f"max cycles ({max_cycles}) reached; stopping. Data is saved and resumable.")
            return 3

    # Downstream stages (offline, no quota). Each must succeed in order.
    for stage in ("story", "cross", "master", "validate"):
        if _stop["flag"] or STOP.exists():
            log("stop requested; exiting cleanly before downstream stages complete")
            return 0
        rc = run_stage(stage)
        log(f"{stage} exited rc={rc}")
        if rc != 0:
            if stage == "validate" and rc == 3:
                log("validate says data is incomplete (rc=3); re-run after interpret finishes")
            return 2
    log("ALL STAGES COMPLETE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
