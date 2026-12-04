#!/usr/bin/env python
"""Stage 5 - Contact sheets.

Base sheets: one per 2 seconds of canonical timeline.
Each base sheet contains exactly 60 canonical positions in a 10-column x 6-row grid,
every cell numbered, timestamped, and linked to its source frame ID.

Specialised sheets (lighting, colour change, camera movement, character movement,
transitions, effects, expressions, composition) are built by selecting canonical
positions from analysis output and rendering them with the same renderer. They are
navigation aids only and never substitute for per-frame analysis.

Usage:
  python make_sheets.py --video RVnC1DSfK30
  python make_sheets.py --video RVnC1DSfK30 --select set.json --kind camera
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SETTINGS = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
RESEARCH = PROJECT_ROOT / "research"
FRAMES = RESEARCH / "extracted-frames"
SHEETS = RESEARCH / "contact-sheets"

COLS = SETTINGS["canonical_timeline"]["contact_sheet_columns"]          # 10
ROWS = SETTINGS["canonical_timeline"]["contact_sheet_rows"]             # 6
PER_SHEET = SETTINGS["canonical_timeline"]["frames_per_contact_sheet"]  # 60
WINDOW = SETTINGS["canonical_timeline"]["contact_sheet_window_seconds"] # 2.0
FPS = SETTINGS["canonical_timeline"]["fps"]

THUMB_W = 108
THUMB_H = 192
LABEL_H = 30
GAP = 2


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_font(size: int):
    for name in ("segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def load_canonical(vid: str) -> list[dict]:
    path = FRAMES / vid / "canonical-timeline.jsonl"
    if not path.exists():
        raise SystemExit(f"missing canonical timeline: {path}")
    out = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                out.append(json.loads(line))
    return out


def render_sheet(vid: str, entries: list[dict], out_path: Path, title: str, meta: dict) -> dict:
    cell_w = THUMB_W + GAP
    cell_h = THUMB_H + LABEL_H + GAP
    width = COLS * cell_w
    height = ROWS * cell_h + 40
    sheet = Image.new("RGB", (width, height), (18, 18, 20))
    draw = ImageDraw.Draw(sheet)
    font_title = load_font(16)
    font_label = load_font(11)
    draw.text((6, 8), title, fill=(235, 235, 235), font=font_title)

    index_map = []
    for pos, entry in enumerate(entries[: PER_SHEET]):
        col = pos % COLS
        row = pos // COLS
        x = col * cell_w
        y = 40 + row * cell_h
        src_index = entry["source_frame_index"]
        frame_path = FRAMES / vid / "frames" / f"{vid}_S{src_index:06d}.png"
        if frame_path.exists():
            with Image.open(frame_path) as im:
                im = im.convert("RGB").resize((THUMB_W, THUMB_H), Image.LANCZOS)
                sheet.paste(im, (x, y))
        else:
            draw.rectangle([x, y, x + THUMB_W, y + THUMB_H], outline=(200, 60, 60))
            draw.text((x + 6, y + THUMB_H // 2), "MISSING", fill=(255, 90, 90), font=font_label)

        label1 = f"#{pos:02d} {entry['time_seconds']:0.3f}s"
        label2 = f"S{src_index:06d}"
        draw.text((x + 3, y + THUMB_H + 1), label1, fill=(225, 225, 225), font=font_label)
        draw.text((x + 3, y + THUMB_H + 13), label2, fill=(150, 195, 150), font=font_label)

        index_map.append({
            "cell": pos,
            "canonical_frame_id": entry["canonical_frame_id"],
            "canonical_index": entry["canonical_index"],
            "time_seconds": entry["time_seconds"],
            "source_frame_id": f"{vid}_S{src_index:06d}",
            "sample_kind": entry["sample_kind"],
            "image_shown": f"{vid}_S{src_index:06d}.png",
        })

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG", optimize=True)
    sidecar = {
        "video_id": vid,
        "sheet": out_path.name,
        "kind": meta.get("kind", "base"),
        "title": title,
        "generated_at_utc": now_utc(),
        "layout": {"columns": COLS, "rows": ROWS, "cells": PER_SHEET,
                   "thumb_w": THUMB_W, "thumb_h": THUMB_H},
        "contains": len(index_map),
        "window": meta.get("window"),
        "cells": index_map,
        "note": "Contact sheets are navigation aids. Per-frame analysis is authoritative.",
    }
    out_path.with_suffix(".json").write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
    return sidecar


def build_base_sheets(vid: str) -> dict:
    canonical = load_canonical(vid)
    outdir = SHEETS / vid
    total_sheets = (len(canonical) + PER_SHEET - 1) // PER_SHEET
    made = 0
    for s in range(total_sheets):
        entries = canonical[s * PER_SHEET:(s + 1) * PER_SHEET]
        if not entries:
            break
        t0 = entries[0]["time_seconds"]
        t1 = entries[-1]["time_seconds"]
        title = f"{vid}  sheet {s+1:03d}/{total_sheets:03d}  {t0:0.2f}s - {t1:0.2f}s  (60 canonical positions @30fps)"
        out = outdir / f"{vid}_CS{s+1:03d}_base.png"
        render_sheet(vid, entries, out, title, {
            "kind": "base",
            "window": {"start_s": t0, "end_s": t1, "canonical_positions": len(entries)},
        })
        made += 1
        if made % 10 == 0:
            print(f"  [{vid}] {made}/{total_sheets} base sheets")

    manifest = {
        "video_id": vid,
        "generated_at_utc": now_utc(),
        "canonical_positions": len(canonical),
        "sheets": total_sheets,
        "frames_per_sheet": PER_SHEET,
        "columns": COLS,
        "rows": ROWS,
        "window_seconds": WINDOW,
        "complete": made == total_sheets and all(
            (outdir / f"{vid}_CS{i+1:03d}_base.png").exists() for i in range(total_sheets)
        ),
    }
    (outdir / "_sheets-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"[sheets] {vid}: {made} base sheets for {len(canonical)} canonical positions")
    return manifest


def build_selection_sheet(vid: str, select_path: Path, kind: str) -> dict:
    """Render a sheet from an explicit selection of canonical indices or frame IDs."""
    canonical = load_canonical(vid)
    by_index = {c["canonical_index"]: c for c in canonical}
    by_id = {c["canonical_frame_id"]: c for c in canonical}

    payload = json.loads(select_path.read_text(encoding="utf-8"))
    raw = payload.get("frames") or payload.get("canonical_indices") or []
    entries = []
    missing = []
    for item in raw[:PER_SHEET]:
        if isinstance(item, dict):
            key = item.get("canonical_index")
            fid = item.get("canonical_frame_id")
            note = item.get("reason")
        else:
            key, fid, note = (item if isinstance(item, int) else None), (item if isinstance(item, str) else None), None
        e = by_index.get(key) if key is not None else (by_id.get(fid) if fid else None)
        if e is None:
            missing.append(item)
            continue
        entries.append({**e, "selection_reason": note})

    out = SHEETS / vid / f"{vid}_CS_{kind}.png"
    sidecar = render_sheet(
        vid, entries, out,
        f"{vid}  {kind}  ({len(entries)} selected positions)",
        {"kind": kind, "window": None, "missing_selections": missing},
    )
    sidecar["missing_selections"] = missing
    out.with_suffix(".json").write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
    print(f"[sheets] {vid}: {kind} sheet with {len(entries)} cells ({len(missing)} missing selections)")
    return sidecar


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage 5 contact sheets")
    ap.add_argument("--video", required=True)
    ap.add_argument("--select", type=Path, help="JSON selection file for a specialised sheet")
    ap.add_argument("--kind", default="selection")
    args = ap.parse_args()

    if args.select:
        build_selection_sheet(args.video, args.select, args.kind)
    else:
        build_base_sheets(args.video)


if __name__ == "__main__":
    sys.exit(main())
