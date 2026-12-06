"""A quota pause belongs to one API key, not to the machine.

A daily cap is per Google project, so a marker written by key A must not stop a
run that is using key B. These tests pin that rule, plus the older behaviour:
an expired marker is removed, and a marker with no fingerprint still blocks
because we cannot tell which key it belongs to.
"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "tools" / "ai-frame-analysis" / "interpret_frames.py"


def load_module():
    tmp = tempfile.TemporaryDirectory()
    os.environ["RESEARCH_DATA_ROOT"] = tmp.name
    os.environ["GOOGLE_API_KEY"] = "test-key-not-used"
    spec = importlib.util.spec_from_file_location("interpret_quota_test", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, tmp


class QuotaMarkerTests(unittest.TestCase):
    def setUp(self):
        self.mod, self.tmp = load_module()
        self.mod.API_KEY = "key-aaa"

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("RESEARCH_DATA_ROOT", None)

    def marker(self) -> Path:
        return self.mod.OUT / "QUOTA_EXHAUSTED.json"

    def test_same_key_is_blocked(self):
        self.mod.write_quota_marker('"retryDelay": "3600s"')
        self.assertTrue(self.mod.quota_pause_active())

    def test_different_key_is_not_blocked(self):
        self.mod.write_quota_marker('"retryDelay": "3600s"')
        self.mod.API_KEY = "key-bbb"
        self.assertFalse(self.mod.quota_pause_active())
        self.assertFalse(self.marker().exists())

    def test_expired_marker_is_removed(self):
        self.mod.write_quota_marker('"retryDelay": "3600s"')
        doc = json.loads(self.marker().read_text(encoding="utf-8"))
        doc["retry_after_utc"] = "2000-01-01T00:00:00Z"
        self.marker().write_text(json.dumps(doc), encoding="utf-8")
        self.assertFalse(self.mod.quota_pause_active())
        self.assertFalse(self.marker().exists())

    def test_legacy_marker_without_fingerprint_still_blocks(self):
        self.mod.OUT.mkdir(parents=True, exist_ok=True)
        self.marker().write_text(json.dumps({
            "retry_after_utc": "2999-01-01T00:00:00Z",
            "detail": "old marker",
        }), encoding="utf-8")
        self.assertTrue(self.mod.quota_pause_active())

    def test_marker_does_not_contain_the_key(self):
        self.mod.write_quota_marker('"retryDelay": "3600s"')
        text = self.marker().read_text(encoding="utf-8")
        self.assertNotIn("key-aaa", text)
        self.assertIn("key_fingerprint", text)


if __name__ == "__main__":
    unittest.main()
