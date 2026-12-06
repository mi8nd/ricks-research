"""The analysed set is analysis-selection.json, not the frozen top-20 ranking.

RVnC1DSfK30 is not publicly served and was replaced by WbRdDyaPuAU (rank 21) in
the derived selection. `top20-ranking.json` must stay untouched, but every stage
that reports per-video results must use the analysed set.
"""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "tools" / "json-builder" / "cross_video.py"


def load_module():
    spec = importlib.util.spec_from_file_location("cross_video_test", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mod.R = self.root
        d = self.root / "selected-videos"
        d.mkdir(parents=True)
        (d / "top20-ranking.json").write_text(json.dumps({
            "ranking": [{"video_id": "RVnC1DSfK30", "rank": 17}],
        }), encoding="utf-8")
        (d / "analysis-selection.json").write_text(json.dumps({
            "analysed_count": 20,
            "ranking": [{"video_id": "WbRdDyaPuAU", "rank": 21}],
        }), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_cross_uses_analysed_selection(self):
        entries = self.mod.load_analysis_entries()
        self.assertEqual([e["video_id"] for e in entries], ["WbRdDyaPuAU"])

    def test_cross_falls_back_to_ranking(self):
        (self.root / "selected-videos" / "analysis-selection.json").unlink()
        entries = self.mod.load_analysis_entries()
        self.assertEqual([e["video_id"] for e in entries], ["RVnC1DSfK30"])


if __name__ == "__main__":
    unittest.main()
