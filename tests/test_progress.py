from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS / "quality-control"))

import progress  # noqa: E402


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")


def write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")


def make_fixture(root: Path) -> None:
    r = root / "research"
    write_json(r / "selected-videos" / "analysis-selection.json", {
        "ranking": [
            {"rank": 1, "video_id": "AAAA", "title": "A", "source_resolution": "1080x1920",
             "original_fps": 30.0},
            {"rank": 2, "video_id": "BBBB", "title": "B", "source_resolution": "1080x1920",
             "original_fps": 30.0},
        ]
    })
    (r / "original-media").mkdir(parents=True, exist_ok=True)
    (r / "metadata").mkdir(parents=True, exist_ok=True)
    (r / "logs").mkdir(parents=True, exist_ok=True)
    (r / "cross-video-analysis").mkdir(parents=True, exist_ok=True)
    (root / "knowledge-base").mkdir(parents=True, exist_ok=True)

    for vid, n in (("AAAA", 3), ("BBBB", 4)):
        (r / "original-media" / f"{vid}.mp4").write_bytes(b"media")
        write_json(r / "metadata" / f"{vid}.streams.json", {"video_id": vid})
        fdir = r / "extracted-frames" / vid
        manifest = [
            {"source_frame_id": f"{vid}_S{i:06d}", "source_frame_index": i,
             "file": f"frames/{vid}_S{i:06d}.png", "pts_time": i / 30}
            for i in range(n)
        ]
        canonical = [
            {"canonical_index": i, "canonical_frame_id": f"{vid}_C{i:06d}",
             "source_frame_id": f"{vid}_S{min(i, n - 1):06d}", "sample_kind": "exact"}
            for i in range(n + 1)
        ]
        write_jsonl(fdir / "frames.manifest.jsonl", manifest)
        write_jsonl(fdir / "canonical-timeline.jsonl", canonical)
        write_json(fdir / "extraction-report.json", {
            "status": "complete", "video_id": vid,
            "source_frame_count": n, "canonical_positions": n + 1,
        })

        metrics_count = n if vid == "AAAA" else 1
        write_jsonl(r / "frame-metrics" / f"{vid}.metrics.jsonl", [
            {"source_frame_id": f"{vid}_S{i:06d}", "source_frame_index": i}
            for i in range(metrics_count)
        ])
        write_json(r / "frame-metrics" / f"{vid}.checkpoint.json", {
            "video_id": vid, "next_index": metrics_count, "total": n,
            "complete": metrics_count == n,
        })

        write_jsonl(r / "frame-interpretations" / f"{vid}.interpretations.jsonl", [
            {"frame_id": f"{vid}_S000000", "source_frame_index": 0,
             "provider": "test", "model": "test"}
        ] if vid == "AAAA" else [])

        if vid == "AAAA":
            write_json(r / "extracted-audio" / f"{vid}.audio-summary.json", {
                "status": "complete", "expected_intervals": n + 1,
            })
            write_jsonl(r / "extracted-audio" / f"{vid}.intervals.jsonl", [
                {"canonical_index": i} for i in range(n + 1)
            ])
            (r / "extracted-audio" / f"{vid}.flac").write_bytes(b"flac")
            write_jsonl(r / "motion-analysis" / f"{vid}.pairs.jsonl", [
                {"pair_id": f"{vid}_P{i:06d}"} for i in range(n - 1)
            ])
            write_json(r / "motion-analysis" / f"{vid}.shots.json", {
                "video_id": vid, "source_frame_count": n,
            })
            write_json(r / "storytelling" / f"{vid}.structure.json", {
                "video_id": vid, "status": "complete",
            })
            write_json(r / "contact-sheets" / vid / "_sheets-manifest.json", {
                "video_id": vid, "canonical_positions": n + 1,
                "sheets": 1, "frames_per_sheet": 60, "complete": True,
            })


class ProgressReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        make_fixture(self.root)
        self.reader = progress.ProgressReader(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_video_counts_and_phase(self) -> None:
        videos = self.reader.load_videos()
        self.assertEqual([v["video_id"] for v in videos], ["AAAA", "BBBB"])
        a = self.reader.video_report(videos[0])
        b = self.reader.video_report(videos[1])
        self.assertEqual(a["source_frames"], 3)
        self.assertEqual(a["metrics_done"], 3)
        self.assertEqual(a["interp_done"], 1)
        self.assertEqual(a["audio_expected"], 4)
        self.assertEqual(a["motion_done"], 2)
        self.assertEqual(a["phase"], "AI 1/3")
        self.assertTrue(a["metrics_complete"])
        self.assertFalse(a["interp_complete"])
        self.assertEqual(b["phase"], "metrics 1/4")
        self.assertEqual(b["audio_expected"], 5)

    def test_aggregate(self) -> None:
        videos = self.reader.load_videos()
        agg = self.reader.aggregate([self.reader.video_report(v) for v in videos])
        self.assertEqual(agg["source_frames"], 7)
        self.assertEqual(agg["metrics_done"], 4)
        self.assertEqual(agg["interp_done"], 1)
        self.assertEqual(agg["audio_expected"], 9)
        self.assertEqual(agg["audio_done"], 4)
        self.assertEqual(agg["motion_expected"], 5)
        self.assertEqual(agg["motion_done"], 2)
        self.assertGreater(agg["weighted_percent"], 0)
        self.assertLess(agg["weighted_percent"], 100)

    def test_health_is_healthy_but_incomplete(self) -> None:
        videos = self.reader.load_videos()
        reports = [self.reader.video_report(v) for v in videos]
        health = self.reader.health(reports, None)
        self.assertTrue(health["healthy"])
        self.assertFalse(health["complete"])
        self.assertEqual(health["failures"], [])

    def test_malformed_middle_line_is_a_failure(self) -> None:
        metrics = self.root / "research" / "frame-metrics" / "AAAA.metrics.jsonl"
        with metrics.open("a", encoding="utf-8") as fh:
            fh.write("{not json}\n")
        videos = self.reader.load_videos()
        reports = [self.reader.video_report(v) for v in videos]
        health = self.reader.health(reports, None)
        self.assertFalse(health["healthy"])
        self.assertTrue(any(c["id"] == "AAAA.metrics.parse" for c in health["failures"]))

    def test_trailing_partial_is_not_counted_as_corruption(self) -> None:
        metrics = self.root / "research" / "frame-metrics" / "AAAA.metrics.jsonl"
        with metrics.open("a", encoding="utf-8") as fh:
            fh.write('{"source_frame_id": "AAAA_S000099"')
        stats = progress.jsonl_stats(metrics, "source_frame_id")
        self.assertEqual(stats["trailing_partial"], 1)
        self.assertEqual(stats["parse_errors"], 0)
        self.assertEqual(stats["valid"], 3)

    def test_stale_state_is_detected(self) -> None:
        write_json(self.root / "logs" / "pipeline-state.json", {
            "status": "running", "pid": 999999, "stage": "metrics",
            "video_id": "BBBB",
        })
        state = self.reader.read_state()
        self.assertIsNotNone(state)
        self.assertFalse(state["pid_alive"])
        self.assertTrue(state["stale"])

    def test_active_state_and_live_rate(self) -> None:
        write_json(self.root / "logs" / "pipeline-state.json", {
            "status": "running", "pid": os.getpid(), "stage": "metrics",
            "video_id": "BBBB", "video_index": 2, "video_total": 2,
            "video_start_units": 0, "video_started_epoch": time.time() - 30,
        })
        doc = self.reader.build()
        self.assertIn("metrics", self.reader.current_summary(doc))
        self.assertIn("BBBB", self.reader.current_summary(doc))
        report = next(r for r in doc["aggregate"]["videos"] if r["video_id"] == "BBBB")
        rate = self.reader.live_rate("metrics", doc["state"], report)
        self.assertIsNotNone(rate)
        self.assertGreater(rate, 0)

    def test_live_rate_ignores_input_prepass(self) -> None:
        state = {
            "status": "running", "pid": os.getpid(), "stage": "metrics",
            "video_id": "BBBB", "video_index": 2, "video_total": 2,
            "video_start_units": 0, "video_started_epoch": time.time() - 600,
        }
        write_json(self.root / "logs" / "pipeline-state.json", state)
        doc = self.reader.build()
        report = next(r for r in doc["aggregate"]["videos"] if r["video_id"] == "BBBB")
        with unittest.mock.patch.object(progress, "file_birth_epoch",
                                        return_value=time.time() - 30):
            rate = self.reader.live_rate("metrics", doc["state"], report)
        self.assertIsNotNone(rate)
        # 1 frame / ~30 s, not 1 frame / 600 s.
        self.assertGreater(rate, 0.01)

    def test_duplicate_interpretation_id_is_a_failure(self) -> None:
        interp = self.root / "research" / "frame-interpretations" / "AAAA.interpretations.jsonl"
        first = interp.read_text(encoding="utf-8").splitlines()[0]
        with interp.open("a", encoding="utf-8") as fh:
            fh.write(first + "\n")
        videos = self.reader.load_videos()
        reports = [self.reader.video_report(v) for v in videos]
        health = self.reader.health(reports, None)
        self.assertFalse(health["healthy"])
        self.assertTrue(any(c["id"] == "AAAA.interp.duplicates" for c in health["failures"]))

    def test_markdown_and_json_writing(self) -> None:
        doc = self.reader.build()
        self.reader.write_reports(doc)
        md = (self.root / "reports" / "progress.md").read_text(encoding="utf-8")
        payload = json.loads((self.root / "reports" / "progress.json").read_text(encoding="utf-8"))
        self.assertIn("Per video", md)
        self.assertIn("AAAA", md)
        self.assertEqual(payload["report_version"], "1.0.0")
        self.assertIn("aggregate", payload)
        self.assertIn("health", payload)


if __name__ == "__main__":
    unittest.main()
