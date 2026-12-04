#!/usr/bin/env python
"""Deduplicate AI interpretation JSONL without losing any record.

The canonical contract is one interpretation per source frame id. Concurrent runs once
produced two records for the same frame. This tool keeps the first record for each
frame_id, copies the complete original file and every later duplicate into
`research/frame-interpretations/_duplicates/`, then atomically rewrites the canonical
file. It is a dry run unless `--apply` is given.

Usage:
  python tools/quality-control/dedupe_interpretations.py
  python tools/quality-control/dedupe_interpretations.py --video VS1Z_Q-Klt8 --apply
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_env = os.environ.get("RESEARCH_DATA_ROOT", "").strip()
DATA_ROOT = Path(_env) if _env else ROOT
INTERP = DATA_ROOT / "research" / "frame-interpretations"
FRAMES = DATA_ROOT / "research" / "extracted-frames"
QUARANTINE = INTERP / "_duplicates"


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def manifest_ids(vid: str) -> list[str]:
    path = FRAMES / vid / "frames.manifest.jsonl"
    if not path.exists():
        return []
    ids = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                try:
                    ids.append(json.loads(line)["source_frame_id"])
                except (json.JSONDecodeError, KeyError):
                    continue
    return ids


def dedupe_one(vid: str, apply: bool) -> dict:
    path = INTERP / f"{vid}.interpretations.jsonl"
    if not path.exists():
        return {"video_id": vid, "status": "absent"}

    records: list[dict] = []
    bad = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            bad += 1
            continue
        if isinstance(obj, dict):
            records.append(obj)
        else:
            bad += 1

    kept: dict[str, dict] = {}
    extras: list[tuple[str | None, dict]] = []
    for rec in records:
        fid = rec.get("frame_id")
        if fid is None:
            extras.append((None, rec))
        elif fid in kept:
            extras.append((fid, rec))
        else:
            kept[fid] = rec

    expected = manifest_ids(vid)
    missing = [fid for fid in expected if fid not in kept] if expected else []
    result = {
        "video_id": vid,
        "status": "ok",
        "lines": len(records),
        "unique": len(kept),
        "duplicates": len(extras),
        "bad_lines": bad,
        "expected": len(expected) if expected else None,
        "missing": len(missing),
    }

    if bad:
        result["status"] = "refused"
        result["reason"] = "malformed lines present; fix them before rewriting"
        return result
    if not extras:
        result["status"] = "clean"
        return result
    if not apply:
        result["status"] = "would-dedupe"
        return result

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    QUARANTINE.mkdir(parents=True, exist_ok=True)
    original = QUARANTINE / f"{vid}.{stamp}.original.jsonl"
    shutil.copy2(path, original)
    if extras:
        qpath = QUARANTINE / f"{vid}.{stamp}.duplicates.jsonl"
        with qpath.open("w", encoding="utf-8") as fh:
            for fid, rec in extras:
                out = dict(rec)
                out["quarantined_at_utc"] = now_utc()
                out["quarantine_reason"] = "duplicate frame_id"
                out["kept_frame_record_interpreted_at_utc"] = (
                    kept.get(fid, {}).get("interpreted_at_utc") if fid else None)
                fh.write(json.dumps(out, ensure_ascii=False) + "\n")
        result["quarantine_file"] = str(qpath.relative_to(DATA_ROOT))
    result["original_file"] = str(original.relative_to(DATA_ROOT))

    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for rec in kept.values():
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    os.replace(tmp, path)
    result["status"] = "deduped"
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", nargs="*", help="video ids; default all interpretation files")
    ap.add_argument("--apply", action="store_true", help="rewrite files (default dry run)")
    args = ap.parse_args()

    if args.video:
        vids = args.video
    else:
        vids = sorted(p.name.split(".interpretations.jsonl")[0]
                      for p in INTERP.glob("*.interpretations.jsonl"))

    changed = 0
    for vid in vids:
        result = dedupe_one(vid, args.apply)
        print(json.dumps(result, ensure_ascii=False))
        if result.get("duplicates"):
            changed += 1
    if changed and not args.apply:
        print(f"\n{changed} file(s) need deduplication; re-run with --apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
