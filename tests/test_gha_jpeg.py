"""The cloud runner extracts 720 px JPEGs; the interpreter must use them as-is.

The canonical manifest names a PNG that does not exist on the runner. These
tests pin two behaviours: resolving the same stem with `.jpg`, and copying a
JPEG that is already at the provider width instead of decoding and re-encoding
it. Both are what keep the GitHub job fast and its records honest about what
the model actually received.
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "tools" / "ai-frame-analysis" / "interpret_frames.py"


def load_module(data_root: Path):
    os.environ["RESEARCH_DATA_ROOT"] = str(data_root)
    os.environ.setdefault("GOOGLE_API_KEY", "test-key-not-used")
    spec = importlib.util.spec_from_file_location("interpret_frames_gha_test", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class GhJpegTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.frames = self.root / "research" / "extracted-frames" / "X" / "frames"
        self.frames.mkdir(parents=True)
        (self.root / "research" / "frame-interpretations").mkdir(parents=True)
        (self.root / "research" / "ai-input-cache").mkdir(parents=True)
        self.mod = load_module(self.root)

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("RESEARCH_DATA_ROOT", None)

    def test_resolve_falls_back_to_jpeg(self):
        rec = {"file": "frames/X_S000001.png"}
        jpg = self.frames / "X_S000001.jpg"
        jpg.write_bytes(b"not-a-real-image")
        got = self.mod.resolve_frame_path(self.frames.parent, rec)
        self.assertEqual(got, jpg)

    def test_prepare_input_copies_jpeg_without_reencoding(self):
        import cv2
        import numpy as np

        src = self.frames / "X_S000001.jpg"
        img = np.zeros((1280, 720, 3), dtype=np.uint8)
        cv2.imwrite(str(src), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
        out = self.root / "research" / "ai-input-cache" / "X" / "X_S000000.jpg"

        meta = self.mod.prepare_input(src, out)

        self.assertEqual(meta["width"], 720)
        self.assertEqual(meta["height"], 1280)
        self.assertEqual(meta["encoder"], "ffmpeg mjpeg -q:v 2")
        self.assertIsNone(meta["quality"])
        self.assertIn("pre-encoded", meta["note"])
        self.assertEqual(out.read_bytes(), src.read_bytes())


if __name__ == "__main__":
    unittest.main()
