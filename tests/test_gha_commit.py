"""Progress must survive a killed job, not only a clean exit.

The GitHub workflow commits at the end, but that step is skipped when a job is
cancelled or the runner dies. `commit_progress` pushes after every video so the
interpretations written so far are never lost. These tests run it against a
throwaway repository with a bare remote.
"""

from __future__ import annotations

import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / "cloud" / "gha" / "run_interpret.py"


def load_driver():
    spec = importlib.util.spec_from_file_location("run_interpret_commit_test", DRIVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class CommitProgressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.repo = base / "work"
        self.remote = base / "remote.git"
        self.repo.mkdir()
        subprocess.run(["git", "init", "--bare", str(self.remote)],
                       check=True, capture_output=True)
        self._git("init", "-b", "main")
        self._git("config", "user.name", "Test")
        self._git("config", "user.email", "test@example.com")
        (self.repo / "README.md").write_text("x", encoding="utf-8")
        self._git("add", "README.md")
        self._git("commit", "-m", "init")
        self._git("remote", "add", "origin", str(self.remote))
        self._git("push", "-u", "origin", "main")
        (self.repo / "research" / "frame-interpretations").mkdir(parents=True)

        self.mod = load_driver()
        self.mod.ROOT = self.repo

    def tearDown(self):
        self.tmp.cleanup()

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=self.repo,
                              check=True, capture_output=True, text=True)

    def _count(self, *args: str) -> int:
        out = self._git(*args).stdout
        return sum(1 for line in out.splitlines() if line.strip())

    def test_writes_are_committed_and_pushed(self):
        rec = self.repo / "research" / "frame-interpretations" / "X.interpretations.jsonl"
        rec.write_text('{"frame_id": "X_S000000"}\n', encoding="utf-8")

        self.assertTrue(self.mod.commit_progress("X"))
        self.assertEqual(self._count("log", "--oneline"), 2)
        self.assertEqual(self._count("--git-dir", str(self.remote), "log",
                                     "--oneline", "main"), 2)

    def test_nothing_to_commit_is_not_an_error(self):
        self.assertFalse(self.mod.commit_progress("X"))
        self.assertEqual(self._count("log", "--oneline"), 1)


if __name__ == "__main__":
    unittest.main()
