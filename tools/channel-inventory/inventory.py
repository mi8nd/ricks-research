#!/usr/bin/env python
"""Stage 3 - Channel inventory and lifetime-view ranking.

Builds a *complete* inventory of the channel's Shorts tab, enriches each entry with
full public metadata, then ranks eligible Shorts by lifetime public view count.

Stages (run in order, each is resumable and cached on disk):
    flat    - dump the /shorts and /videos tabs via yt-dlp
    detail  - fetch full per-video public metadata (skips already-cached IDs)
    build   - write full-inventory.json + top20-ranking.json + selection-report.md

Nothing here downloads media. Metadata only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RESEARCH = PROJECT_ROOT / "research"
INV = RESEARCH / "channel-inventory"
SEL = RESEARCH / "selected-videos"
RAW = INV / "raw"
CACHE = INV / "yt-metadata-cache"

SETTINGS = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
CHANNEL = json.loads((PROJECT_ROOT / "config" / "channel-config.json").read_text(encoding="utf-8"))

YTDLP = SETTINGS["binaries"]["ytdlp"]
SHORTS_URL = CHANNEL["channel"]["shorts_url"]
VIDEOS_URL = CHANNEL["channel"]["url"] + "/videos"


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_dirs() -> None:
    for d in (INV, SEL, RAW, CACHE, RESEARCH / "metadata" / "yt"):
        d.mkdir(parents=True, exist_ok=True)


def ytdlp_version() -> str:
    try:
        out = subprocess.run([YTDLP, "--version"], capture_output=True, text=True, timeout=60)
        return out.stdout.strip()
    except Exception as exc:  # pragma: no cover
        return f"unavailable: {exc}"


def run_flat(url: str, out_path: Path, label: str) -> dict:
    """Dump a channel tab as a single JSON object."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists() and out_path.stat().st_size > 1000:
        print(f"[flat] cached: {out_path.name}")
        return json.loads(out_path.read_text(encoding="utf-8"))

    cmd = [
        YTDLP,
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        "--ignore-errors",
        url,
    ]
    print(f"[flat] fetching {label}: {url}")
    t0 = time.time()
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=900)
    if proc.returncode != 0 and not proc.stdout.strip():
        raise SystemExit(f"[flat] FAILED {label} rc={proc.returncode}\n{proc.stderr[-2000:]}")
    data = json.loads(proc.stdout)
    if data is None:
        data = {"entries": [], "note": "yt-dlp returned null (tab likely empty)"}
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    n = len(data.get("entries") or [])
    print(f"[flat] {label}: {n} entries in {time.time()-t0:.1f}s -> {out_path.name}")
    if proc.stderr.strip():
        (INV / f"flat-{label}.stderr.log").write_text(proc.stderr, encoding="utf-8")
    return data


def cmd_flat() -> None:
    ensure_dirs()
    shorts = run_flat(SHORTS_URL, RAW / "shorts-tab.json", "shorts")
    videos = run_flat(VIDEOS_URL, RAW / "videos-tab.json", "videos")
    info = {
        "channel_handle": CHANNEL["channel"]["handle"],
        "channel_url": CHANNEL["channel"]["url"],
        "shorts_entries": len(shorts.get("entries") or []),
        "videos_tab_entries": len(videos.get("entries") or []),
        "shorts_tab_reported_total": (shorts.get("playlist_count") or shorts.get("n_entries")),
        "shorts_tab_channel": shorts.get("channel") or shorts.get("uploader"),
        "shorts_tab_channel_id": shorts.get("channel_id") or shorts.get("uploader_id"),
        "videos_tab_channel": videos.get("channel") or videos.get("uploader"),
        "collected_at_utc": now_utc(),
        "ytdlp_version": ytdlp_version(),
        "note": "Flat tab listing. Full per-video fields come from the 'detail' stage.",
    }
    (INV / "channel-info.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    print(json.dumps(info, indent=2))


def collect_ids() -> tuple[list[dict], list[dict]]:
    shorts = json.loads((RAW / "shorts-tab.json").read_text(encoding="utf-8"))
    videos_path = RAW / "videos-tab.json"
    videos = json.loads(videos_path.read_text(encoding="utf-8")) if videos_path.exists() else {"entries": []}
    s_entries = [e for e in (shorts.get("entries") or []) if e and e.get("id")]
    v_entries = [e for e in (videos.get("entries") or []) if e and e.get("id")]
    return s_entries, v_entries


def fetch_detail(video_id: str) -> dict | None:
    """Fetch and cache full public metadata for one video. Returns None on failure."""
    cached = CACHE / f"{video_id}.json"
    if cached.exists() and cached.stat().st_size > 200:
        try:
            return json.loads(cached.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            cached.rename(CACHE / f"{video_id}.corrupt.json")

    url = f"https://www.youtube.com/watch?v={video_id}"
    cmd = [
        YTDLP,
        "--skip-download",
        "--no-warnings",
        "--dump-single-json",
        "--no-playlist",
        url,
    ]
    for attempt in range(1, 4):
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=180)
        except subprocess.TimeoutExpired:
            time.sleep(3 * attempt)
            continue
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            cached.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            return data
        err = (proc.stderr or "")[-800:]
        if "Private video" in err or "members-only" in err.lower() or "unavailable" in err.lower():
            (CACHE / f"{video_id}.unavailable.txt").write_text(err, encoding="utf-8")
            return None
        time.sleep(3 * attempt)
    (CACHE / f"{video_id}.error.txt").write_text("detail fetch failed after retries", encoding="utf-8")
    return None


def cmd_detail(limit: int | None = None) -> None:
    ensure_dirs()
    s_entries, _ = collect_ids()
    ids = [e["id"] for e in s_entries]
    if limit:
        ids = ids[:limit]

    manifest_path = INV / "detail-fetch-progress.jsonl"
    done = set()
    if manifest_path.exists():
        for line in manifest_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    done.add(json.loads(line)["video_id"])
                except Exception:
                    pass

    todo = [v for v in ids if v not in done]
    print(f"[detail] {len(ids)} shorts, {len(done)} already recorded, {len(todo)} to fetch")
    t0 = time.time()
    with manifest_path.open("a", encoding="utf-8") as fh:
        for i, vid in enumerate(todo, 1):
            data = fetch_detail(vid)
            rec = {
                "video_id": vid,
                "status": "ok" if data else "unavailable",
                "fetched_at_utc": now_utc(),
            }
            fh.write(json.dumps(rec) + "\n")
            fh.flush()
            ok = "ok" if data else "UNAVAILABLE"
            print(f"  [{i}/{len(todo)}] {vid} {ok} ({time.time()-t0:.0f}s elapsed)")
    print(f"[detail] finished in {time.time()-t0:.0f}s")


ISO_DUR_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$")


def parse_iso_duration(value: str | None) -> float | None:
    if not value:
        return None
    m = ISO_DUR_RE.match(value.strip())
    if not m:
        return None
    h, mi, s = m.groups()
    total = 0.0
    if h:
        total += int(h) * 3600
    if mi:
        total += int(mi) * 60
    if s:
        total += float(s)
    return total


def pick_resolution(data: dict) -> dict | None:
    formats = data.get("formats") or []
    best = None
    for f in formats:
        w, h = f.get("width"), f.get("height")
        if not w or not h or f.get("vcodec") in (None, "none"):
            continue
        area = int(w) * int(h)
        if best is None or area > best[0]:
            best = (area, w, h, f.get("fps"), f.get("tbr"))
    if best is None:
        return None
    return {"width": best[1], "height": best[2], "fps": best[3], "tbr_kbps": best[4]}


def audio_characteristics(data: dict) -> dict | None:
    formats = [f for f in (data.get("formats") or []) if f.get("acodec") not in (None, "none")]
    if not formats:
        return None
    f = formats[-1]
    return {
        "acodec": f.get("acodec"),
        "abr_kbps": f.get("abr"),
        "asr_hz": f.get("asr"),
        "audio_channels": f.get("audio_channels"),
    }


def build_record(entry: dict, detail: dict | None, tab: str) -> dict:
    vid = entry["id"]
    url = f"https://www.youtube.com/shorts/{vid}"
    rec = {
        "video_id": vid,
        "url": url,
        "watch_url": f"https://www.youtube.com/watch?v={vid}",
        "source_tab": tab,
        "title": None,
        "description": None,
        "published_at": None,
        "duration_seconds": None,
        "view_count": None,
        "like_count": None,
        "comment_count": None,
        "source_availability": "unknown",
        "source_resolution": None,
        "original_fps": None,
        "original_audio": None,
        "metadata_collected_at_utc": now_utc(),
        "metadata_source": "yt-dlp",
        "fields_unavailable": [],
    }

    if detail:
        rec["title"] = detail.get("title")
        rec["description"] = detail.get("description")
        rec["view_count"] = detail.get("view_count")
        rec["like_count"] = detail.get("like_count")
        rec["comment_count"] = detail.get("comment_count")
        rec["duration_seconds"] = detail.get("duration")
        rec["published_at"] = detail.get("upload_date")
        if detail.get("release_timestamp"):
            rec["published_timestamp_utc"] = datetime.fromtimestamp(
                detail["release_timestamp"], tz=timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
        rec["availability"] = detail.get("availability")
        rec["source_availability"] = "available" if detail.get("formats") else "metadata_only"
        res = pick_resolution(detail)
        if res:
            rec["source_resolution"] = f"{res['width']}x{res['height']}"
            rec["original_fps"] = res["fps"]
        rec["original_audio"] = audio_characteristics(detail)
        rec["is_short"] = detail.get("webpage_url_basename") == "shorts" or "/shorts/" in (detail.get("webpage_url") or "")
        for key in ("title", "description", "view_count", "duration_seconds"):
            if rec.get(key) is None:
                rec["fields_unavailable"].append(key)
    else:
        # fall back to the flat listing
        rec["title"] = entry.get("title")
        rec["view_count"] = entry.get("view_count")
        rec["source_availability"] = "unavailable"
        rec["fields_unavailable"] = ["description", "published_at", "duration_seconds", "like_count", "comment_count"]
        rec["detail_status"] = "unavailable"
    return rec


def cmd_build() -> None:
    ensure_dirs()
    s_entries, v_entries = collect_ids()

    shorts_ids = [e["id"] for e in s_entries]
    videos_ids = [e["id"] for e in v_entries]

    records: list[dict] = []
    seen: set[str] = set()
    for entry in s_entries:
        vid = entry["id"]
        if vid in seen:
            continue
        seen.add(vid)
        detail = None
        p = CACHE / f"{vid}.json"
        if p.exists():
            try:
                detail = json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                detail = None
        records.append(build_record(entry, detail, "shorts"))

    long_form = []
    for entry in v_entries:
        vid = entry["id"]
        if vid in seen:
            continue
        long_form.append(
            {
                "video_id": vid,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "title": entry.get("title"),
                "view_count": entry.get("view_count"),
                "reason_excluded": "listed on /videos tab, not the /shorts tab",
            }
        )

    elig_cfg = CHANNEL["selection"]["eligibility"]
    for rec in records:
        reasons = []
        if rec["duration_seconds"] is None:
            reasons.append("duration unknown")
        elif rec["duration_seconds"] > elig_cfg["max_duration_seconds"]:
            reasons.append(f"duration {rec['duration_seconds']}s > {elig_cfg['max_duration_seconds']}s")
        if rec["view_count"] is None:
            reasons.append("view count unavailable")
        rec["eligible"] = not reasons
        rec["eligibility_reason"] = "eligible" if not reasons else "; ".join(reasons)

    eligible = [r for r in records if r["eligible"]]
    eligible.sort(key=lambda r: (-(r["view_count"] or 0), -(r["like_count"] or 0), r["published_at"] or "9999"))

    for i, rec in enumerate(eligible, 1):
        rec["rank"] = i
    top20 = eligible[: CHANNEL["selection"]["target_count"]]

    inventory = {
        "inventory_version": "1.0.0",
        "channel": CHANNEL["channel"]["handle"],
        "generated_at_utc": now_utc(),
        "ytdlp_version": ytdlp_version(),
        "shorts_tab_entries": len(shorts_ids),
        "shorts_tab_unique_ids": len(set(shorts_ids)),
        "short_records": len(records),
        "eligible_short_records": len(eligible),
        "ineligible_short_records": len(records) - len(eligible),
        "long_form_entries_seen": len(long_form),
        "long_form_excluded": long_form,
        "ranking_method": CHANNEL["selection"]["ranking"],
        "completeness": {
            "shorts_enumeration": "complete" if len(set(shorts_ids)) == len(shorts_ids) else "duplicate_ids_present",
            "detail_metadata": f"{sum(1 for r in records if 'detail_status' not in r)}/{len(records)} records have full metadata",
        },
        "videos": sorted(records, key=lambda r: -(r["view_count"] or 0)),
    }

    (INV / "full-inventory.json").write_text(json.dumps(inventory, indent=2, ensure_ascii=False), encoding="utf-8")

    ranking = {
        "ranking_version": "1.0.0",
        "channel": CHANNEL["channel"]["handle"],
        "generated_at_utc": now_utc(),
        "method": CHANNEL["selection"]["ranking"],
        "metric": "lifetime public view count (yt-dlp reported)",
        "snapshot_note": "Public view counts are a point-in-time snapshot and change continuously.",
        "selected_count": len(top20),
        "distinct_ids": len({r["video_id"] for r in top20}),
        "ranking": [
            {
                "rank": i,
                "video_id": r["video_id"],
                "title": r["title"],
                "url": r["url"],
                "view_count": r["view_count"],
                "like_count": r["like_count"],
                "comment_count": r["comment_count"],
                "published_at": r["published_at"],
                "duration_seconds": r["duration_seconds"],
                "source_resolution": r["source_resolution"],
                "original_fps": r["original_fps"],
                "eligible": r["eligible"],
            }
            for i, r in enumerate(top20, 1)
        ],
    }
    (SEL / "top20-ranking.json").write_text(json.dumps(ranking, indent=2, ensure_ascii=False), encoding="utf-8")

    total_dur = sum(r["duration_seconds"] or 0 for r in top20)
    lines = [
        "# Shorts selection report",
        "",
        f"Generated: {ranking['generated_at_utc']}",
        f"Channel: {CHANNEL['channel']['handle']}",
        f"yt-dlp: {inventory['ytdlp_version']}",
        "",
        f"- Shorts entries enumerated: **{inventory['shorts_tab_unique_ids']}** unique IDs",
        f"- Short records built: **{inventory['short_records']}**",
        f"- Eligible after filters: **{inventory['eligible_short_records']}**",
        f"- Long-form entries excluded: **{inventory['long_form_entries_seen']}**",
        f"- Selected: **{len(top20)}**",
        f"- Combined duration of selection: **{total_dur:.1f}s** ({total_dur/60:.2f} min)",
        "",
        "## Ranking (lifetime public views, descending)",
        "",
        "| # | Video ID | Title | Views | Duration | Resolution | Published |",
        "|---|---|---|---|---|---|---|",
    ]
    for i, r in enumerate(top20, 1):
        title = (r["title"] or "").replace("|", "\\|")
        lines.append(
            f"| {i} | `{r['video_id']}` | {title} | {r['view_count']:,} | "
            f"{r['duration_seconds']}s | {r['source_resolution'] or '?'} | {r['published_at'] or '?'} |"
        )
    lines += [
        "",
        "## Method",
        "",
        "Eligibility: listed on the /shorts tab, duration ≤ 180 s, view count available, unique ID.",
        "Ranking: lifetime public view count descending; ties broken by like count then earliest publication.",
        "Recency is not an input to the ranking.",
        "",
        "## Honesty notes",
        "",
        "- View counts are a snapshot taken at the timestamp above.",
        "- Frame rate and resolution come from yt-dlp's reported format list; they are confirmed "
        "again by ffprobe on the actual media in Stage 4.",
        "- Entries on the /videos tab are recorded as excluded, not dropped.",
    ]
    (SEL / "selection-report.md").write_text("\n".join(lines), encoding="utf-8")

    print(f"[build] shorts={len(records)} eligible={len(eligible)} selected={len(top20)} total_duration={total_dur:.1f}s")
    print(f"[build] distinct selected ids: {len({r['video_id'] for r in top20})}")
    print(f"[build] wrote full-inventory.json, top20-ranking.json, selection-report.md")


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage 3 channel inventory")
    ap.add_argument("stage", choices=["flat", "detail", "build"])
    ap.add_argument("--limit", type=int, default=None, help="limit detail fetches (debugging only)")
    args = ap.parse_args()
    if args.stage == "flat":
        cmd_flat()
    elif args.stage == "detail":
        cmd_detail(args.limit)
    elif args.stage == "build":
        cmd_build()


if __name__ == "__main__":
    sys.exit(main())
