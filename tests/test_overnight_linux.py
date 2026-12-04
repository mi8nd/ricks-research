"""Pure-logic tests for the Linux cloud runner (cloud/overnight_linux.py).

The cloud runner is the POSIX counterpart of the Windows overnight runner. Its waiting
and retry decisions must match: sleep only while a quota marker is in the future, resume
on rc=0, sleep on a fresh quota marker, back off on transient failures, give up after the
attempt limit.
"""

from __future__ import annotations

import importlib.util
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("overnight_linux", ROOT / "cloud" / "overnight_linux.py")
assert SPEC and SPEC.loader
overnight_linux = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(overnight_linux)


def iso(delta_hours: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=delta_hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


class OvernightLinuxTests(unittest.TestCase):
    def test_marker_in_future_is_active(self):
        marker = {"retry_after_utc": iso(2)}
        self.assertIsNotNone(overnight_linux.marker_wake_epoch(marker))

    def test_marker_in_past_is_inactive(self):
        marker = {"retry_after_utc": iso(-2)}
        self.assertIsNone(overnight_linux.marker_wake_epoch(marker))

    def test_missing_marker_is_inactive(self):
        self.assertIsNone(overnight_linux.marker_wake_epoch(None))
        self.assertIsNone(overnight_linux.marker_wake_epoch({}))

    def test_decide_success(self):
        self.assertEqual(overnight_linux.decide(0, False, 0)[0], "done")

    def test_decide_quota_pause(self):
        self.assertEqual(overnight_linux.decide(3, True, 0)[0], "sleep_marker")
        self.assertEqual(overnight_linux.decide(2, True, 0)[0], "sleep_marker")

    def test_decide_incomplete_without_marker_gives_up(self):
        self.assertEqual(overnight_linux.decide(3, False, 0)[0], "give_up")

    def test_decide_lock_backs_off(self):
        self.assertEqual(overnight_linux.decide(4, False, 0)[0], "backoff")

    def test_decide_gives_up_after_attempt_limit(self):
        self.assertEqual(overnight_linux.decide(1, False, 3)[0], "give_up")


if __name__ == "__main__":
    unittest.main()
