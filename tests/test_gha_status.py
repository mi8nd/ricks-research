"""The phone-readable status file must count unique committed frame ids.

`reports/cloud-status.json` is how the user decides whether to tap "Run
workflow" from a phone. If it double-counted a resumed frame or ignored the
manifest length, it would tell them to stop when work remains (or the reverse).
"""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "cloud" / "gha" / "write_status.py"


def load_script():
    spec = importlib.util.spec_from_file_location("write_status_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class CloudStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        r = self.root / "research"
        (r / "selected-videos").mkdir(parents=True)
        (r / "selected-videos" / "analysis-selection.json").write_text(json.dumps(
            {"ranking": [{"video_id": "A"}, {"video_id": "B"}]}), encoding="utf-8")
        self._manifest(r, "A", 3)
        self._manifest(r, "B", 2)
        self._interp(r, "A", ["A_S000000", "A_S000001", "A_S000000"])
        # B has no interpretations file at all
        self.mod = load_script()

    def tearDown(self):
        self.tmp.cleanup()

    def _manifest(self, r: Path, vid: str, n: int) -> None:
        d = r / "extracted-frames" / vid
        d.mkdir(parents=True)
        (d / "frames.manifest.jsonl").write_text("".join(
            json.dumps({"source_frame_id": f"{vid}_S{i:06d}"}) + "\n"
            for i in range(n)), encoding="utf-8")

    def _interp(self, r: Path, vid: str, ids: list[str]) -> None:
        d = r / "frame-interpretations"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{vid}.interpretations.jsonl").write_text("".join(
            json.dumps({"frame_id": i}) + "\n" for i in ids), encoding="utf-8")

    def status(self) -> dict:
        return json.loads((self.root / "reports" / "cloud-status.json").read_text(
            encoding="utf-8"))

    def test_counts_unique_ids_and_missing_files(self):
        self.assertEqual(self.mod.main(["--root", str(self.root)]), 0)
        doc = self.status()
        self.assertEqual(doc["done"], 2)
        self.assertEqual(doc["total"], 5)
        self.assertEqual(doc["percent"], 40.0)
        self.assertEqual(doc["remaining_frames"], 3)
        self.assertFalse(doc["complete"])

    def test_complete_when_every_manifest_is_covered(self):
        self._interp(self.root / "research", "A",
                     ["A_S000000", "A_S000001", "A_S000002"])
        self._interp(self.root / "research", "B", ["B_S000000", "B_S000001"])
        self.assertEqual(self.mod.main(["--root", str(self.root)]), 0)
        self.assertTrue(self.status()["complete"])


if __name__ == "__main__":
    unittest.main()
