from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools" / "quality-control"
sys.path.insert(0, str(TOOLS))

import overnight as ov  # noqa: E402


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class OvernightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # ---------- marker ----------

    def test_marker_wake_in_future(self) -> None:
        wake = time.time() + 3600
        marker = {"retry_after_utc": utc_iso(datetime.fromtimestamp(wake, timezone.utc))}
        got = ov.marker_wake_epoch(marker)
        self.assertIsNotNone(got)
        self.assertAlmostEqual(got, wake, delta=2)

    def test_marker_in_past_returns_none(self) -> None:
        marker = {"retry_after_utc": utc_iso(datetime.now(timezone.utc) - timedelta(hours=1))}
        self.assertIsNone(ov.marker_wake_epoch(marker))

    def test_missing_or_invalid_marker_returns_none(self) -> None:
        self.assertIsNone(ov.marker_wake_epoch(None))
        self.assertIsNone(ov.marker_wake_epoch({}))
        self.assertIsNone(ov.marker_wake_epoch({"retry_after_utc": "not-a-date"}))

    def test_read_marker_ignores_invalid_json(self) -> None:
        p = self.root / "QUOTA_EXHAUSTED.json"
        p.write_text("{not json}", encoding="utf-8")
        self.assertIsNone(ov.read_marker(p))
        p.write_text(json.dumps({"retry_after_utc": utc_iso(
            datetime.now(timezone.utc) + timedelta(hours=2))}), encoding="utf-8")
        self.assertIsNotNone(ov.read_marker(p))

    # ---------- decisions ----------

    def test_decide_done_on_zero(self) -> None:
        action, _ = ov.decide(0, has_fresh_marker=False, attempts=0)
        self.assertEqual(action, "done")

    def test_decide_sleep_marker_on_quota_stop(self) -> None:
        for rc in (2, 3):
            action, _ = ov.decide(rc, has_fresh_marker=True, attempts=0)
            self.assertEqual(action, "sleep_marker")

    def test_decide_backoff_on_transient(self) -> None:
        action, _ = ov.decide(2, has_fresh_marker=False, attempts=0)
        self.assertEqual(action, "backoff")
        action, _ = ov.decide(1, has_fresh_marker=False, attempts=1)
        self.assertEqual(action, "backoff")
        action, _ = ov.decide(4, has_fresh_marker=False, attempts=0)
        self.assertEqual(action, "backoff")

    def test_decide_give_up_on_incomplete_validation(self) -> None:
        action, _ = ov.decide(3, has_fresh_marker=False, attempts=0)
        self.assertEqual(action, "give_up")

    def test_decide_give_up_after_max_attempts(self) -> None:
        action, reason = ov.decide(1, has_fresh_marker=False, attempts=ov.MAX_ATTEMPTS)
        self.assertEqual(action, "give_up")
        self.assertIn("attempts", reason)

    # ---------- active-run detection ----------

    def test_pipeline_active_with_live_lock_pid(self) -> None:
        lock = self.root / "run.lock"
        lock.write_text(str(os.getpid()), encoding="utf-8")
        self.assertTrue(ov.pipeline_active(None, lock))

    def test_pipeline_inactive_with_dead_lock_pid(self) -> None:
        lock = self.root / "run.lock"
        lock.write_text("2147483647", encoding="utf-8")
        self.assertFalse(ov.pipeline_active({"status": "running", "pid": 2147483647}, lock))

    def test_pipeline_inactive_when_state_not_running(self) -> None:
        lock = self.root / "run.lock"
        self.assertFalse(ov.pipeline_active({"status": "complete", "pid": None}, lock))

    def test_pipeline_active_with_live_state_pid(self) -> None:
        self.assertTrue(ov.pipeline_active(
            {"status": "running", "pid": os.getpid()}, self.root / "absent.lock"))

    # ---------- sleeping ----------

    def test_sleep_until_past_returns_immediately(self) -> None:
        started = time.time()
        self.assertTrue(ov.sleep_until(started - 5, stop_path=None, poll_s=0.01))
        self.assertLess(time.time() - started, 2)

    def test_sleep_until_honors_stop_file(self) -> None:
        stop = self.root / "overnight.stop"
        stop.write_text("", encoding="utf-8")
        started = time.time()
        self.assertFalse(ov.sleep_until(started + 60, stop_path=stop, poll_s=0.01))
        self.assertLess(time.time() - started, 2)


if __name__ == "__main__":
    unittest.main()
