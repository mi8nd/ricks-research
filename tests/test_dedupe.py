from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools" / "quality-control"
sys.path.insert(0, str(TOOLS))

import dedupe_interpretations as dedupe  # noqa: E402


class DedupeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.saved = {
            "DATA_ROOT": dedupe.DATA_ROOT,
            "INTERP": dedupe.INTERP,
            "FRAMES": dedupe.FRAMES,
            "QUARANTINE": dedupe.QUARANTINE,
        }
        dedupe.DATA_ROOT = self.root
        dedupe.INTERP = self.root / "research" / "frame-interpretations"
        dedupe.FRAMES = self.root / "research" / "extracted-frames"
        dedupe.QUARANTINE = dedupe.INTERP / "_duplicates"
        dedupe.INTERP.mkdir(parents=True)
        (dedupe.FRAMES / "VID").mkdir(parents=True)
        with (dedupe.FRAMES / "VID" / "frames.manifest.jsonl").open("w", encoding="utf-8") as fh:
            for i in range(3):
                fh.write(json.dumps({"source_frame_id": f"VID_S{i:06d}"}) + "\n")
        rows = [
            {"frame_id": "VID_S000000", "n": 1},
            {"frame_id": "VID_S000001", "n": 2},
            {"frame_id": "VID_S000000", "n": 3},
            {"frame_id": "VID_S000002", "n": 4},
        ]
        self.path = dedupe.INTERP / "VID.interpretations.jsonl"
        with self.path.open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")

    def tearDown(self) -> None:
        for name, value in self.saved.items():
            setattr(dedupe, name, value)
        self.tmp.cleanup()

    def test_dry_run_does_not_modify(self) -> None:
        result = dedupe.dedupe_one("VID", apply=False)
        self.assertEqual(result["status"], "would-dedupe")
        self.assertEqual(result["duplicates"], 1)
        self.assertEqual(len(self.path.read_text(encoding="utf-8").splitlines()), 4)

    def test_apply_keeps_first_and_quarantines_extras(self) -> None:
        result = dedupe.dedupe_one("VID", apply=True)
        self.assertEqual(result["status"], "deduped")
        rows = [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r["frame_id"] for r in rows], ["VID_S000000", "VID_S000001", "VID_S000002"])
        self.assertEqual(rows[0]["n"], 1)
        originals = list(dedupe.QUARANTINE.glob("VID.*.original.jsonl"))
        duplicates = list(dedupe.QUARANTINE.glob("VID.*.duplicates.jsonl"))
        self.assertEqual(len(originals), 1)
        self.assertEqual(len(duplicates), 1)
        self.assertEqual(len(originals[0].read_text(encoding="utf-8").splitlines()), 4)
        self.assertEqual(len(duplicates[0].read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(dedupe.dedupe_one("VID", apply=False)["status"], "clean")


if __name__ == "__main__":
    unittest.main()
