"""Production rules must cite resolvable source frames, never invented references."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_validator():
    spec = importlib.util.spec_from_file_location(
        "validate_production_rules_test",
        ROOT / "tools" / "quality-control" / "validate.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ProductionRuleSupportTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_validator()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mod.R = self.root / "research"
        self.mod.R.mkdir()
        self.vid = "TESTVIDEO01"
        frame_dir = self.mod.R / "extracted-frames" / self.vid
        frame_dir.mkdir(parents=True)
        rows = [
            {
                "canonical_frame_id": f"{self.vid}_C{i:06d}",
                "source_frame_id": f"{self.vid}_S{i:06d}",
                "canonical_index": i,
                "source_frame_index": i,
                "time_seconds": i / 30,
            }
            for i in range(3)
        ]
        (frame_dir / "canonical-timeline.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )

    def tearDown(self):
        self.tmp.cleanup()

    def write_kb(self, rules):
        path = self.root / "style-bible.json"
        path.write_text(
            json.dumps({"production_specification": {"rules": rules}}), encoding="utf-8"
        )
        return path

    @staticmethod
    def rule(frame_id):
        return {
            "rule_id": "PR-001",
            "category": "timing",
            "support": [
                {
                    "video_id": "TESTVIDEO01",
                    "frame_id": frame_id,
                    "time_seconds": 0.0,
                }
            ],
        }

    def status(self, checks, check_id):
        return next(c["status"] for c in checks if c["id"] == check_id)

    def test_real_source_frame_reference_passes(self):
        checks = self.mod.check_production_rules(self.write_kb([self.rule("TESTVIDEO01_S000002")]))
        self.assertEqual(self.status(checks, "kb.production_rules.count"), "pass")
        self.assertEqual(self.status(checks, "kb.production_rules.support_resolves"), "pass")

    def test_invented_frame_reference_fails(self):
        checks = self.mod.check_production_rules(self.write_kb([self.rule("TESTVIDEO01_S999999")]))
        self.assertEqual(self.status(checks, "kb.production_rules.support_resolves"), "fail")

    def test_rule_without_support_fails(self):
        rule = self.rule("TESTVIDEO01_S000000")
        rule["support"] = []
        checks = self.mod.check_production_rules(self.write_kb([rule]))
        self.assertEqual(self.status(checks, "kb.production_rules.support_resolves"), "fail")

    def test_empty_rule_set_fails(self):
        checks = self.mod.check_production_rules(self.write_kb([]))
        self.assertEqual(self.status(checks, "kb.production_rules.count"), "fail")


if __name__ == "__main__":
    unittest.main()
