"""Story segmentation must stay inside the canonical timeline.

`LUGcyIwlcto` and `GM9UKnZ6JFw` have one more audio interval than canonical
frames. The story stage used raw audio positions as canonical indices, so the
extra interval could be marked as a boundary and indexed past the end
(`IndexError`). These tests pin the bounds and the AI-record mapping.
"""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "tools" / "storytelling-analysis" / "segment_story.py"


def load_module():
    spec = importlib.util.spec_from_file_location("segment_story_test", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


class SegmentStoryTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mod.R = self.root
        self.vid = "TESTVID0001"

    def tearDown(self):
        self.tmp.cleanup()

    def make_inputs(self, audio_extra: bool, interp_rows: list[dict]) -> None:
        n = 5
        canonical = [{
            "canonical_frame_id": f"{self.vid}_C{i:06d}",
            "canonical_index": i,
            "source_frame_id": f"{self.vid}_S{i:06d}",
            "source_frame_index": i,
            "time_seconds": round(i / 30, 6),
        } for i in range(n)]
        metrics = [{
            "source_frame_index": i,
            "brightness": {"luma": {"mean_0_1": 0.5}},
            "color": {"hsv": {"mean_saturation_0_1": 0.3}},
        } for i in range(n)]
        audio = [{
            "canonical_index": i,
            "rms": 0.1,
            "rms_dbfs": -20.0,
            "silence": i >= 3,
        } for i in range(n)]
        if audio_extra:
            audio.append({"canonical_index": n, "rms": 0.0, "rms_dbfs": -90.0,
                          "silence": True})

        base = self.root / "extracted-frames" / self.vid
        write_jsonl(base / "canonical-timeline.jsonl", canonical)
        write_jsonl(self.root / "frame-metrics" / f"{self.vid}.metrics.jsonl", metrics)
        write_jsonl(self.root / "extracted-audio" / f"{self.vid}.intervals.jsonl", audio)
        write_jsonl(self.root / "motion-analysis" / f"{self.vid}.pairs.jsonl", [])
        write_jsonl(self.root / "frame-interpretations" / f"{self.vid}.interpretations.jsonl",
                    interp_rows)

    def test_extra_audio_interval_does_not_index_past_the_end(self):
        self.make_inputs(audio_extra=True, interp_rows=[{
            "frame_id": f"{self.vid}_S000000", "canonical_indices": [0],
            "character_count": 1, "characters": [],
        }])
        doc = self.mod.build(self.vid)
        self.assertEqual(doc["canonical_frames"], 5)
        for seg in doc["segments"]:
            self.assertLess(seg["start_index"], 5)
            self.assertLess(seg["end_index"], 5)
            self.assertGreaterEqual(seg["end_index"], seg["start_index"])

    def test_interp_canonical_indices_drive_character_change_boundary(self):
        # The production policy coalesces boundaries closer than 5 s; lower the
        # thresholds here so the mapping itself is what is asserted.
        self.mod.MIN_SEGMENT_FRAMES = 1
        self.mod.CHARACTER_STABLE_FRAMES = 1
        self.make_inputs(audio_extra=False, interp_rows=[
            {"frame_id": f"{self.vid}_S000000", "canonical_indices": [0],
             "character_count": 1, "characters": []},
            {"frame_id": f"{self.vid}_S000002", "canonical_indices": [2],
             "character_count": 2, "characters": []},
        ])
        doc = self.mod.build(self.vid)
        starts = [s["start_index"] for s in doc["segments"]]
        self.assertIn(2, starts)

    def test_short_boundaries_are_coalesced_into_coarse_segments(self):
        self.mod.CHARACTER_STABLE_FRAMES = 1
        self.make_inputs(audio_extra=False, interp_rows=[
            {"frame_id": f"{self.vid}_S000000", "canonical_indices": [0],
             "character_count": 1, "characters": []},
            {"frame_id": f"{self.vid}_S000002", "canonical_indices": [2],
             "character_count": 2, "characters": []},
        ])
        doc = self.mod.build(self.vid)
        starts = [s["start_index"] for s in doc["segments"]]
        self.assertEqual(starts, [0])
        self.assertGreaterEqual(doc["segmentation_policy"]["boundaries_coalesced"], 1)

    def test_segments_cover_the_last_canonical_frame(self):
        self.make_inputs(audio_extra=True, interp_rows=[{
            "frame_id": f"{self.vid}_S000000", "canonical_indices": [0],
            "character_count": 0, "characters": [],
        }])
        doc = self.mod.build(self.vid)
        self.assertEqual(doc["segments"][-1]["end_index"], 4)


if __name__ == "__main__":
    unittest.main()
