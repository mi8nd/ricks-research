#!/usr/bin/env python3
"""Write a phone-readable progress file after every workflow run.

The Actions page alone cannot answer "is there work left?" — a green run can
mean "interpreted a video" or "the quota was already spent, nothing to do".
This script counts the committed interpretations against the manifests and
writes `reports/cloud-status.json`, which the commit step keeps in the repo.

Read it on a phone at:
https://github.com/mi8nd/ricks-research/blob/main/reports/cloud-status.json
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from math import ceil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def read_jsonl(p: Path) -> list[dict]:
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Write reports/cloud-status.json")
    ap.add_argument("--root", default=None, help="repository root (default: this checkout)")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve() if args.root else ROOT
    r = root / "research"

    selection = json.loads(
        (r / "selected-videos" / "analysis-selection.json").read_text(encoding="utf-8"))
    videos = []
    done_total = frame_total = 0
    for entry in selection.get("ranking", []):
        vid = entry["video_id"]
        manifest = read_jsonl(r / "extracted-frames" / vid / "frames.manifest.jsonl")
        ids = {rec.get("frame_id") for rec in
               read_jsonl(r / "frame-interpretations" / f"{vid}.interpretations.jsonl")}
        done = min(len(ids - {None}), len(manifest))
        frame_total += len(manifest)
        done_total += done
        videos.append({"video_id": vid, "done": done, "total": len(manifest),
                       "complete": done >= len(manifest)})

    remaining = frame_total - done_total
    run_id = os.environ.get("GITHUB_RUN_ID") or ""
    doc = {
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "done": done_total,
        "total": frame_total,
        "percent": round(100.0 * done_total / frame_total, 1) if frame_total else 0.0,
        "remaining_frames": remaining,
        "remaining_requests_at_32_per_request": ceil(remaining / 32),
        "complete": remaining == 0,
        "run_id": run_id,
        "run_url": f"https://github.com/mi8nd/ricks-research/actions/runs/{run_id}"
                   if run_id else "",
        "videos": videos,
    }
    out = root / "reports" / "cloud-status.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    print(f"[status] {done_total}/{frame_total} ({doc['percent']}%), "
          f"{remaining} frames left, complete={doc['complete']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
