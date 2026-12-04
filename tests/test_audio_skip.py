"""The audio stage must not rewrite an analysis that is already complete.

`run_all -From interpret` re-enters the audio stage after the AI stage finishes. This
test pins the idempotency guard that keeps the verified `intervals.jsonl` and
`audio-summary.json` untouched in that case.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "audio-analysis"))

import analyze_audio  # noqa: E402


class AudioSkipTests(unittest.TestCase):
    def _with_audio_dir(self, directory: Path):
        original = analyze_audio.AUDIO
        analyze_audio.AUDIO = directory
        return original

    def test_complete_analysis_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "X.flac").write_bytes(b"not real audio")
            summary = {"status": "complete", "interval_coverage_complete": True, "marker": 1}
            (d / "X.audio-summary.json").write_text(json.dumps(summary), encoding="utf-8")
            (d / "X.intervals.jsonl").write_text('{"kept": true}\n', encoding="utf-8")
            before = (d / "X.intervals.jsonl").read_text(encoding="utf-8")

            original = self._with_audio_dir(d)
            try:
                got = analyze_audio.analyse("X")
            finally:
                analyze_audio.AUDIO = original

            self.assertEqual(got.get("marker"), 1)
            self.assertEqual((d / "X.intervals.jsonl").read_text(encoding="utf-8"), before)

    def test_incomplete_analysis_is_recomputed(self):
        # A summary that does not claim full coverage must NOT short-circuit: the empty
        # FLAC makes soundfile raise, which proves the code went past the guard.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "Y.flac").write_bytes(b"")
            (d / "Y.audio-summary.json").write_text(
                json.dumps({"status": "complete", "interval_coverage_complete": False}),
                encoding="utf-8",
            )
            (d / "Y.intervals.jsonl").write_text("{}\n", encoding="utf-8")

            original = self._with_audio_dir(d)
            try:
                with self.assertRaises(Exception):
                    analyze_audio.analyse("Y")
            finally:
                analyze_audio.AUDIO = original


if __name__ == "__main__":
    unittest.main()
