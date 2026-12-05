"""One bad record must not cost a full recursive split.

The 2026-12-05 cloud run spent ~110 of its 500 daily requests re-requesting
batches whose responses were only partly usable. `parse_response` used to fail
the whole batch on a single missing/malformed record, and `interpret_with_split`
then halved it recursively (up to 63 requests to isolate 32 frames). These
tests pin the salvage rule: keep every valid record, re-request only the rest.
"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "tools" / "ai-frame-analysis" / "interpret_frames.py"


def load_module():
    tmp = tempfile.TemporaryDirectory()
    os.environ["RESEARCH_DATA_ROOT"] = tmp.name
    os.environ.setdefault("GOOGLE_API_KEY", "test-key-not-used")
    spec = importlib.util.spec_from_file_location("interpret_partial_test", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, tmp


def valid_item(fid: str) -> dict:
    item = {k: "x" for k in (
        "scene_description", "character_count", "characters", "objects", "environment",
        "lighting_appearance", "shadow_appearance", "composition",
        "foreground_background", "visual_effects", "narrative_purpose",
        "continuity_with_previous", "uncertainty")}
    item["scene_description"] = "A visible test frame with enough description text."
    item["character_count"] = 0
    item["characters"] = []
    item["objects"] = []
    item["confidence"] = 0.7
    item["frame_id"] = fid
    return item


class PartialParseTests(unittest.TestCase):
    def setUp(self):
        self.mod, self.tmp = load_module()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("RESEARCH_DATA_ROOT", None)

    def test_valid_records_are_kept_when_one_is_missing(self):
        text = json.dumps([valid_item("A"), valid_item("B")])
        by_id, missing, err = self.mod.parse_response(text, ["A", "B", "C"])
        self.assertEqual(set(by_id), {"A", "B"})
        self.assertEqual(missing, ["C"])
        self.assertEqual(err, "")

    def test_malformed_record_is_reported_not_fatal(self):
        bad = valid_item("C")
        del bad["objects"]
        text = json.dumps([valid_item("A"), valid_item("B"), bad])
        by_id, missing, err = self.mod.parse_response(text, ["A", "B", "C"])
        self.assertEqual(set(by_id), {"A", "B"})
        self.assertEqual(missing, ["C"])
        self.assertEqual(err, "")

    def test_unusable_envelope_is_a_hard_error(self):
        by_id, missing, err = self.mod.parse_response("sorry, no json here", ["A"])
        self.assertEqual(by_id, {})
        self.assertEqual(missing, ["A"])
        self.assertIn("no JSON", err)

    def test_partial_response_only_rerequests_missing_frames(self):
        def fake_call(frames):
            items = [valid_item(f["source_frame_id"]) for f in frames]
            if len(frames) == 2:
                return items[:1], "partial: 1 missing", 0.0, "partial", {}
            return items, "", 0.0, "ok", {}

        frames = [{"source_frame_id": "A"}, {"source_frame_id": "B"}]
        with mock.patch.object(self.mod, "call_provider", side_effect=fake_call):
            groups = self.mod.interpret_with_split(frames)

        got = [f["source_frame_id"] for pairs, _, _ in groups for f, _ in pairs]
        self.assertEqual(sorted(got), ["A", "B"])


if __name__ == "__main__":
    unittest.main()
