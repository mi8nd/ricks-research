#!/usr/bin/env python
"""Prove the VM decoded every video identically to the machine that ran stages 1-6.

The 49.5 GB of PNGs are never uploaded; the VM re-extracts them from the 862 MB of
original media. This check compares each new `extraction-report.json` against
`cloud/expected-frames.json` (generated from the original Windows extraction):

  * the source file's SHA-256 must match (same input bytes);
  * the decoded source frame count must match (same ffmpeg result);
  * the canonical 30 fps position count must match.

Any mismatch is reported and the exit code is 1. Nothing is deleted or rewritten.

Run from the project root, after `run_pipeline.py --stage frames` finishes:
  python3 cloud/verify_frames.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = ROOT / "cloud" / "expected-frames.json"
FRAMES = ROOT / "research" / "extracted-frames"


def main() -> int:
    if not EXPECTED.exists():
        print(f"missing {EXPECTED}")
        return 2
    expected = json.loads(EXPECTED.read_text(encoding="utf-8")).get("videos", [])
    if not expected:
        print("expected-frames.json has no videos")
        return 2

    problems: list[str] = []
    checked = 0
    for item in expected:
        vid = item["video_id"]
        report = FRAMES / vid / "extraction-report.json"
        if not report.exists():
            problems.append(f"{vid}: missing extraction-report.json (frames not extracted yet)")
            continue
        try:
            got = json.loads(report.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            problems.append(f"{vid}: unreadable extraction-report.json ({exc})")
            continue
        checked += 1
        if got.get("source_sha256") != item.get("source_sha256"):
            problems.append(f"{vid}: source sha256 differs (media upload corrupted?)")
        if got.get("source_frame_count") != item.get("source_frame_count"):
            problems.append(
                f"{vid}: source_frame_count {got.get('source_frame_count')} "
                f"!= expected {item.get('source_frame_count')}"
            )
        if got.get("canonical_positions") != item.get("canonical_positions"):
            problems.append(
                f"{vid}: canonical_positions {got.get('canonical_positions')} "
                f"!= expected {item.get('canonical_positions')}"
            )

    print(f"checked {checked}/{len(expected)} videos")
    if problems:
        print("MISMATCH - do not continue until this is resolved:")
        for p in problems:
            print("  -", p)
        return 1
    print("OK: every video decoded identically to the original extraction")
    return 0


if __name__ == "__main__":
    sys.exit(main())
