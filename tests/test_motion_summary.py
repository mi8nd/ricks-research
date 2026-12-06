import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_motion_module():
    spec = importlib.util.spec_from_file_location(
        "analyze_motion", ROOT / "tools" / "motion-analysis" / "analyze_motion.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MotionSummaryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_motion_module()

    def test_summary_is_rebuilt_from_existing_pairs(self):
        """A resumed/complete run must not publish an empty summary."""
        records = [
            {
                "to_index": 1,
                "time_end_s": 0.033,
                "flow": {"mean_magnitude_px": 1.0},
                "cut_evidence": {"is_hard_cut": False},
            },
            {
                "to_index": 2,
                "time_end_s": 0.067,
                "flow": {"mean_magnitude_px": 3.0},
                "cut_evidence": {
                    "is_hard_cut": True,
                    "signals": {"histogram_distance": 0.5},
                },
            },
            {"to_index": 3, "status": "failed", "error": "boom"},
            {
                "to_index": 4,
                "time_end_s": 0.133,
                "flow": {"mean_magnitude_px": 2.0},
                "cut_evidence": {"is_hard_cut": False},
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pairs.jsonl"
            path.write_text(
                "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
            )
            cuts, mags = self.mod.summarize_pairs(path)

        self.assertEqual(mags, [1.0, 3.0, 2.0])
        self.assertEqual(len(cuts), 1)
        self.assertEqual(cuts[0]["index"], 2)
        self.assertAlmostEqual(cuts[0]["hist_distance"], 0.5)


if __name__ == "__main__":
    unittest.main()
