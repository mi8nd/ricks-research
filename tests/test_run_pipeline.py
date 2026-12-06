from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

import run_pipeline  # noqa: E402


class RunPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.saved = {
            "PROJECT_ROOT": run_pipeline.PROJECT_ROOT,
            "PY": run_pipeline.PY,
            "TOOLS": run_pipeline.TOOLS,
            "LOGS": run_pipeline.LOGS,
            "R": run_pipeline.R,
            "STATE": run_pipeline.STATE,
        }
        run_pipeline.PROJECT_ROOT = self.root
        run_pipeline.PY = sys.executable
        run_pipeline.TOOLS = self.root / "tools"
        run_pipeline.LOGS = self.root / "logs"
        run_pipeline.R = self.root / "research"
        run_pipeline.STATE = run_pipeline.LOGS / "pipeline-state.json"
        run_pipeline.LOGS.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        for name, value in self.saved.items():
            setattr(run_pipeline, name, value)
        self.tmp.cleanup()

    def test_run_lock_blocks_live_owner_and_replaces_stale(self) -> None:
        lock = run_pipeline.LOGS / run_pipeline.LOCK_NAME
        lock.write_text(str(os.getppid()), encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertFalse(run_pipeline.acquire_run_lock())
        self.assertIn("another pipeline run is active", out.getvalue())

        lock.write_text("2147483647", encoding="utf-8")
        self.assertTrue(run_pipeline.acquire_run_lock())
        self.assertEqual(lock.read_text(encoding="utf-8").strip(), str(os.getpid()))
        run_pipeline.release_run_lock()
        self.assertFalse(lock.exists())

    def test_streams_child_output_and_writes_log(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            rc, secs = run_pipeline.run(
                ["-c", "print('alpha'); print('beta')"], "stream.log", timeout=10)
        self.assertEqual(rc, 0)
        self.assertLess(secs, 10)
        self.assertIn("alpha", out.getvalue())
        self.assertIn("beta", out.getvalue())
        log = (self.root / "logs" / "stream.log").read_text(encoding="utf-8")
        self.assertIn("alpha", log)
        self.assertIn("beta", log)

    def test_timeout_kills_child_and_returns_minus_nine(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            rc, secs = run_pipeline.run(
                ["-c", "import time; time.sleep(30)"], "timeout.log", timeout=1)
        self.assertEqual(rc, -9)
        self.assertLess(secs, 15)
        log = (self.root / "logs" / "timeout.log").read_text(encoding="utf-8")
        self.assertIn("TIMEOUT", log)

    def test_video_ids_prefers_selection_and_skips_unavailable(self) -> None:
        sel = self.root / "research" / "selected-videos"
        sel.mkdir(parents=True, exist_ok=True)
        (sel / "analysis-selection.json").write_text(json.dumps({
            "ranking": [{"video_id": "A"}, {"video_id": "B"}]
        }), encoding="utf-8")
        (sel / "media-availability.json").write_text(json.dumps({
            "videos": {"B": {"available": False, "reason": "test"}}
        }), encoding="utf-8")
        self.assertEqual(run_pipeline.video_ids(), ["A"])

    def test_stage_commands_point_at_real_tools(self) -> None:
        run_pipeline.TOOLS = TOOLS
        cmds = run_pipeline.stage_commands("metrics", "VID")
        self.assertEqual(len(cmds), 1)
        self.assertTrue(cmds[0][0].endswith("analyze_frames.py"))
        self.assertEqual(cmds[0][-1], "VID")

    def test_set_state_is_atomic_and_readable(self) -> None:
        run_pipeline.set_state(status="running", stage="metrics", video_id="VID")
        state = json.loads(run_pipeline.STATE.read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["stage"], "metrics")
        self.assertEqual(state["video_id"], "VID")
        self.assertIn("updated_at_utc", state)

    def test_stage_units_counts_existing_jsonl(self) -> None:
        metrics = self.root / "research" / "frame-metrics" / "VID.metrics.jsonl"
        metrics.parent.mkdir(parents=True, exist_ok=True)
        metrics.write_text('{"a":1}\n{"a":2}\n', encoding="utf-8")
        self.assertEqual(run_pipeline.stage_units("metrics", "VID"), 2)

    def test_global_stages_are_in_stage_order(self) -> None:
        # run_global computes STAGE_ORDER.index(stage); a missing global stage
        # crashed the cross stage with ValueError before any work ran.
        for stage in ("cross", "master", "reports", "validate"):
            self.assertIn(stage, run_pipeline.STAGE_ORDER)
        self.assertEqual(run_pipeline.STAGE_ORDER[-4:], ["cross", "master", "reports", "validate"])

    def test_all_runs_only_per_video_stages(self) -> None:
        # --stage all must not try to run cross/master/validate once per video.
        self.assertEqual(list(run_pipeline.PER_VIDEO_STAGES), [
            "inspect", "frames", "audio_extract", "sheets",
            "metrics", "interpret", "audio_analyze", "motion", "story",
        ])
        for stage in ("cross", "master", "validate"):
            self.assertNotIn(stage, run_pipeline.PER_VIDEO_STAGES)
        for stage in run_pipeline.GLOBAL_STAGES:
            self.assertIn(stage, run_pipeline.STAGE_TIMEOUTS)


if __name__ == "__main__":
    unittest.main()
