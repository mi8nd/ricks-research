#!/usr/bin/env python
"""Stage 13 - Data validation and coverage accounting.

Runs whether or not the research is finished. An unfinished research run is reported as
`incomplete`, never as `pass`. Nothing here repairs data: it reports, with expected and
actual counts, so the owning agent can fix the cause.

Writes:
  knowledge-base/validation-report.json
  reports/coverage-report.md
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
R = PROJECT_ROOT / "research"
KB = PROJECT_ROOT / "knowledge-base"
REPORTS = PROJECT_ROOT / "reports"
SETTINGS = json.loads((PROJECT_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
SCHEMA = json.loads((PROJECT_ROOT / "config" / "analysis-schema.json").read_text(encoding="utf-8"))
FPS = SETTINGS["canonical_timeline"]["fps"]


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                out.append({"__parse_error__": line[:200]})
    return out


def check(cid: str, status: str, expected=None, actual=None, details=None, severity="error") -> dict:
    return {
        "id": cid,
        "status": status,
        "severity": severity if status != "pass" else "info",
        "expected": expected,
        "actual": actual,
        "details": details,
    }


def validate_video(vid: str, rank: int) -> tuple[dict, list[dict]]:
    checks: list[dict] = []
    fdir = R / "extracted-frames" / vid
    ext_report_p = fdir / "extraction-report.json"

    cov = {
        "expected_frames": 0,
        "source_frames": 0,
        "extracted_frames": 0,
        "analyzed_frames": 0,
        "interpreted_frames": 0,
        "missing_frames": None,
        "audio_intervals_expected": 0,
        "audio_intervals_present": 0,
        "missing_audio_intervals": None,
    }

    # --- extraction
    if not ext_report_p.exists():
        checks.append(check(f"{vid}.extraction", "fail", "extraction-report.json", "absent",
                            "Stage 4b not run for this video"))
        return {"video_id": vid, "rank": rank, "coverage": cov, "present": False}, checks

    ext = json.loads(ext_report_p.read_text(encoding="utf-8"))
    manifest = read_jsonl(fdir / "frames.manifest.jsonl")
    canonical = read_jsonl(fdir / "canonical-timeline.jsonl")
    cov["extracted_frames"] = len(manifest)
    cov["source_frames"] = len(manifest)
    cov["expected_frames"] = len(canonical)

    if ext.get("status") != "complete":
        checks.append(check(f"{vid}.extraction.status", "fail", "complete", ext.get("status"),
                            f"problems: {ext.get('problems')}"))
    else:
        checks.append(check(f"{vid}.extraction.status", "pass", "complete", "complete"))

    if len(manifest) != ext.get("source_frame_count"):
        checks.append(check(f"{vid}.extraction.count", "fail", ext.get("source_frame_count"),
                            len(manifest), "manifest line count differs from the extraction report"))
    else:
        checks.append(check(f"{vid}.extraction.count", "pass", len(manifest), len(manifest)))

    # --- frame id uniqueness + contiguity
    ids = [m.get("source_frame_id") for m in manifest]
    dupes = len(ids) - len(set(ids))
    checks.append(check(f"{vid}.frame_ids.unique", "pass" if dupes == 0 else "fail", 0, dupes))
    idxs = [m.get("source_frame_index") for m in manifest]
    contiguous = idxs == list(range(len(manifest)))
    checks.append(check(f"{vid}.frame_index.contiguous", "pass" if contiguous else "fail",
                        f"0..{len(manifest)-1}", f"{idxs[:3]}...{idxs[-3:]}" if idxs else "none"))

    # --- canonical timeline integrity
    if canonical:
        cidx = [c["canonical_index"] for c in canonical]
        contig_c = cidx == list(range(len(canonical)))
        checks.append(check(f"{vid}.canonical.contiguous", "pass" if contig_c else "fail",
                            f"0..{len(canonical)-1}", f"n={len(canonical)}"))
        missing_src = [c["source_frame_id"] for c in canonical if c["source_frame_id"] not in set(ids)]
        checks.append(check(f"{vid}.canonical.links", "pass" if not missing_src else "fail",
                            0, len(missing_src), missing_src[:5]))
        kinds = {}
        for c in canonical:
            kinds[c["sample_kind"]] = kinds.get(c["sample_kind"], 0) + 1
        checks.append(check(f"{vid}.canonical.sample_kinds", "pass", None, kinds, severity="info"))
    else:
        checks.append(check(f"{vid}.canonical.missing", "fail", "canonical-timeline.jsonl", "absent"))

    # --- metrics
    metrics = read_jsonl(R / "frame-metrics" / f"{vid}.metrics.jsonl")
    cov["analyzed_frames"] = len(metrics)
    parsed_errors = sum(1 for m in metrics if "__parse_error__" in m)
    checks.append(check(f"{vid}.metrics.json_parse", "pass" if parsed_errors == 0 else "fail", 0, parsed_errors))
    mid = {m.get("source_frame_id") for m in metrics if "__parse_error__" not in m}
    missing_metrics = [i for i in ids if i not in mid]
    checks.append(check(f"{vid}.metrics.coverage", "pass" if not missing_metrics else "fail",
                        len(ids), len(mid), missing_metrics[:5]))

    # --- interpretations (one per ORIGINAL source frame; canonical positions inherit them)
    interp = read_jsonl(R / "frame-interpretations" / f"{vid}.interpretations.jsonl")
    cov["interpreted_frames"] = len(interp)
    iids = [i.get("frame_id") for i in interp]
    dup_i = len(iids) - len(set(iids))
    checks.append(check(f"{vid}.interp.unique", "pass" if dup_i == 0 else "fail", 0, dup_i))
    src_ids = set(ids)
    bad_ids = [i for i in iids if i not in src_ids]
    checks.append(check(f"{vid}.interp.frame_ids_exist", "pass" if not bad_ids else "fail", 0, len(bad_ids), bad_ids[:5]))
    missing_interp = [i for i in ids if i not in set(iids)]
    checks.append(check(f"{vid}.interp.coverage_all_source_frames",
                        "pass" if not missing_interp else "fail",
                        len(ids), len(set(iids) & src_ids), missing_interp[:5]))
    # every canonical position must resolve to an interpreted source frame
    canon_src = {c["source_frame_id"] for c in canonical}
    unresolved = [c for c in canon_src if c not in set(iids)]
    checks.append(check(f"{vid}.interp.canonical_resolvable",
                        "pass" if not unresolved else "fail",
                        len(canon_src), len(canon_src) - len(unresolved), unresolved[:5]))
    no_provider = [i for i in interp if not i.get("provider") or not i.get("model")]
    checks.append(check(f"{vid}.interp.provenance", "pass" if not no_provider else "fail",
                        0, len(no_provider), "every interpretation must name provider and model"))
    wrong_class = [i for i in interp if i.get("source") != "ai_interpretation"]
    checks.append(check(f"{vid}.interp.source_class", "pass" if not wrong_class else "fail",
                        0, len(wrong_class)))
    bad_conf = [i for i in interp
                if not isinstance(i.get("confidence"), (int, float)) or not 0 <= i["confidence"] <= 1]
    checks.append(check(f"{vid}.interp.confidence", "pass" if not bad_conf else "fail", 0, len(bad_conf)))
    short_desc = [i for i in interp if len(str(i.get("scene_description", "")).strip()) < 20]
    checks.append(check(f"{vid}.interp.description_quality", "pass" if not short_desc else "fail",
                        0, len(short_desc)))

    # --- audio
    audio_sum = R / "extracted-audio" / f"{vid}.audio-summary.json"
    if audio_sum.exists():
        a = json.loads(audio_sum.read_text(encoding="utf-8"))
        intervals = read_jsonl(R / "extracted-audio" / f"{vid}.intervals.jsonl")
        cov["audio_intervals_present"] = len(intervals)
        if a.get("status") == "complete":
            cov["audio_intervals_expected"] = a.get("expected_intervals", 0)
            checks.append(check(f"{vid}.audio.status", "pass", "complete", "complete", severity="info"))
        else:
            checks.append(check(f"{vid}.audio.status", "fail", "complete", a.get("status"),
                                a.get("reason"), severity="warning"))
        if cov["audio_intervals_expected"]:
            checks.append(check(f"{vid}.audio.coverage",
                                "pass" if len(intervals) == cov["audio_intervals_expected"] else "fail",
                                cov["audio_intervals_expected"], len(intervals)))
        gaps = []
        for i, rec in enumerate(intervals):
            if rec.get("canonical_index") != i:
                gaps.append(i)
        checks.append(check(f"{vid}.audio.contiguous", "pass" if not gaps else "fail", 0, len(gaps), gaps[:8]))
    else:
        checks.append(check(f"{vid}.audio.missing", "fail", "audio-summary.json", "absent", severity="warning"))

    # --- motion
    pairs = read_jsonl(R / "motion-analysis" / f"{vid}.pairs.jsonl")
    if pairs:
        expected_pairs = max(len(ids) - 1, 0)
        failed = sum(1 for p in pairs if p.get("status") == "failed")
        checks.append(check(f"{vid}.motion.coverage", "pass" if len(pairs) >= expected_pairs else "fail",
                            expected_pairs, len(pairs)))
        checks.append(check(f"{vid}.motion.failures", "pass" if failed == 0 else "fail", 0, failed,
                            severity="warning"))
    else:
        checks.append(check(f"{vid}.motion.missing", "fail", "pairs.jsonl", "absent", severity="warning"))

    cov["missing_frames"] = max(len(ids) - cov["analyzed_frames"], 0)
    if cov["audio_intervals_expected"]:
        cov["missing_audio_intervals"] = cov["audio_intervals_expected"] - cov["audio_intervals_present"]

    present = True
    return {"video_id": vid, "rank": rank, "coverage": cov, "present": present,
            "canonical_resolved": not unresolved,
            "names": {"frames": len(manifest), "canonical": len(canonical),
                      "metrics": len(metrics), "interpretations": len(interp)}}, checks


def check_production_rules(kb_path: Path) -> list[dict]:
    checks = []
    if not kb_path.exists():
        return [check("kb.production_rules", "fail", "master JSON", "absent")]
    kb = json.loads(kb_path.read_text(encoding="utf-8"))
    rules = (kb.get("production_specification") or {}).get("rules") or []
    checks.append(check("kb.production_rules.count", "pass" if rules else "fail", ">=1", len(rules)))
    bad = []
    for rule in rules:
        sup = rule.get("support") or []
        if not sup:
            bad.append((rule.get("rule_id"), "no support"))
            continue
        for s in sup:
            vid = s.get("video_id")
            fid = s.get("frame_id")
            if not vid or not fid:
                bad.append((rule.get("rule_id"), "incomplete support ref"))
                continue
            pattern = re.compile(rf"^{re.escape(vid)}_S[0-9]{{6}}$")
            canonical_path = R / "extracted-frames" / vid / "canonical-timeline.jsonl"
            if not canonical_path.exists():
                bad.append((rule.get("rule_id"), f"unknown video {vid}"))
                continue
            known = set()
            with canonical_path.open(encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        c = json.loads(line)
                        known.add(c["canonical_frame_id"])
                        known.add(c["source_frame_id"])
            if fid not in known:
                bad.append((rule.get("rule_id"), f"unknown frame {fid}"))
    checks.append(check("kb.production_rules.support_resolves", "pass" if not bad else "fail",
                        0, len(bad), bad[:8]))
    return checks


def main() -> int:
    KB.mkdir(parents=True, exist_ok=True)
    REPORTS.mkdir(parents=True, exist_ok=True)

    ranking_p = R / "selected-videos" / "top20-ranking.json"
    checks: list[dict] = []
    per_video = []

    if not ranking_p.exists():
        checks.append(check("ranking.exists", "fail", "top20-ranking.json", "absent",
                            "Run Stage 3 build first"))
        ranking = {"ranking": [], "selected_count": 0}
    else:
        ranking = json.loads(ranking_p.read_text(encoding="utf-8"))
        entries = ranking.get("ranking", [])
        checks.append(check("ranking.selected_count", "pass" if len(entries) == 20 else "fail", 20, len(entries)))
        ids = [e["video_id"] for e in entries]
        checks.append(check("ranking.distinct_ids", "pass" if len(set(ids)) == len(ids) else "fail",
                            len(ids), len(set(ids))))
        order_ok = all(
            (entries[i]["view_count"] or 0) >= (entries[i + 1]["view_count"] or 0)
            for i in range(len(entries) - 1)
        )
        checks.append(check("ranking.sorted_desc", "pass" if order_ok else "fail",
                            "descending view_count", "descending" if order_ok else "not descending"))

    selection_p = R / "selected-videos" / "analysis-selection.json"
    analysed_entries = ranking.get("ranking", [])
    if selection_p.exists():
        try:
            selection = json.loads(selection_p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            selection = {}
        if selection.get("ranking"):
            analysed_entries = selection["ranking"]
            checks.append(check(
                "selection.analysed_count",
                "pass" if len(analysed_entries) == 20 else "fail",
                20, len(analysed_entries),
                "analysis-selection.json applies the documented replacement of the "
                "unavailable RVnC1DSfK30; the frozen ranking is not modified."))
    else:
        checks.append(check("selection.exists", "fail", "analysis-selection.json",
                            "absent", "Falling back to the frozen top-20 list."))

    for entry in analysed_entries:
        rep, vchecks = validate_video(entry["video_id"], entry["rank"])
        per_video.append(rep)
        checks.extend(vchecks)

    # aggregate coverage
    agg = {
        "expected_frames": sum(p["coverage"]["expected_frames"] for p in per_video),
        "source_frames": sum(p["coverage"].get("source_frames", 0) for p in per_video),
        "extracted_frames": sum(p["coverage"]["extracted_frames"] for p in per_video),
        "analyzed_frames": sum(p["coverage"]["analyzed_frames"] for p in per_video),
        "interpreted_frames": sum(p["coverage"]["interpreted_frames"] for p in per_video),
        "audio_intervals_expected": sum(p["coverage"]["audio_intervals_expected"] for p in per_video),
        "audio_intervals_present": sum(p["coverage"]["audio_intervals_present"] for p in per_video),
    }
    agg["missing_frames"] = agg["source_frames"] - agg["extracted_frames"]
    agg["missing_audio_intervals"] = agg["audio_intervals_expected"] - agg["audio_intervals_present"]
    agg["canonical_positions_resolved"] = sum(1 for p in per_video if p.get("canonical_resolved"))

    checks.extend(check_production_rules(KB / "ricks_clips_style_bible.json"))

    # --- master JSON schema validation
    kb_path = KB / "ricks_clips_style_bible.json"
    if kb_path.exists():
        try:
            import jsonschema
            jsonschema.validate(json.loads(kb_path.read_text(encoding="utf-8")), SCHEMA)
            checks.append(check("kb.schema", "pass", "schema valid", "schema valid"))
        except Exception as exc:
            checks.append(check("kb.schema", "fail", "schema valid", "invalid",
                                str(exc)[:1200]))
    else:
        checks.append(check("kb.exists", "fail", "ricks_clips_style_bible.json", "absent"))

    # --- overall status
    hard_failures = [c for c in checks if c["status"] == "fail" and c["severity"] == "error"]
    warnings = [c for c in checks if c["status"] == "fail" and c["severity"] == "warning"]
    complete_coverage = (
        agg["source_frames"] > 0
        and agg["extracted_frames"] == agg["source_frames"]
        and agg["analyzed_frames"] == agg["source_frames"]
        and agg["interpreted_frames"] == agg["source_frames"]
        and agg["canonical_positions_resolved"] == len(per_video)
        and agg["missing_audio_intervals"] <= 0
    )
    if hard_failures:
        overall = "incomplete" if not complete_coverage else "fail"
    elif complete_coverage and not warnings:
        overall = "pass"
    else:
        overall = "incomplete"

    report = {
        "report_version": "1.0.0",
        "generated_at_utc": now_utc(),
        "overall_status": overall,
        "status_derivation": {
            "hard_failures": len(hard_failures),
            "warnings": len(warnings),
            "complete_coverage": complete_coverage,
            "rule": "pass requires zero failures and complete frame/audio coverage; "
                    "an unfinished run is 'incomplete', never 'pass'",
        },
        "coverage": agg,
        "per_video": [{k: v for k, v in p.items() if k != "names"} | {"counts": p.get("names")} for p in per_video],
        "checks_total": len(checks),
        "checks_failed": len([c for c in checks if c["status"] == "fail"]),
        "checks": checks,
        "unresolved_uncertainties": [
            "Camera-vs-object motion is indeterminate in flat 2D art when the whole frame translates coherently.",
            "Luminance values are display-referred, not photometric.",
            "Depth-of-field and foreground/background separation are low-confidence proxies.",
            "No audience-retention data is available from public sources; no retention claim is made.",
        ],
    }
    (KB / "validation-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    lines = [
        "# Coverage report",
        "",
        f"Generated: {report['generated_at_utc']}",
        f"**Overall status: `{overall}`**",
        "",
        "## Aggregate coverage",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Expected canonical frames | {agg['expected_frames']:,} |",
        f"| Extracted source frames | {agg['extracted_frames']:,} |",
        f"| Numerically analyzed frames | {agg['analyzed_frames']:,} |",
        f"| AI-interpreted canonical frames | {agg['interpreted_frames']:,} |",
        f"| Missing frames | {agg['missing_frames']:,} |",
        f"| Audio intervals expected | {agg['audio_intervals_expected']:,} |",
        f"| Audio intervals present | {agg['audio_intervals_present']:,} |",
        f"| Missing audio intervals | {agg['missing_audio_intervals']:,} |",
        "",
        "## Per video",
        "",
        "| # | Video | Frames | Canonical | Metrics | Interpreted | Audio | Status |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for p in per_video:
        n = p.get("names") or {}
        st = "present" if p.get("present") else "not extracted"
        lines.append(
            f"| {p['rank']} | `{p['video_id']}` | {n.get('frames', 0):,} | {n.get('canonical', 0):,} | "
            f"{n.get('metrics', 0):,} | {n.get('interpretations', 0):,} | "
            f"{p['coverage']['audio_intervals_present']:,} | {st} |"
        )
    lines += [
        "",
        "## Failed checks",
        "",
    ]
    failed = [c for c in checks if c["status"] == "fail"]
    if not failed:
        lines.append("None.")
    else:
        for c in failed[:200]:
            lines.append(f"- `{c['id']}` ({c['severity']}): expected `{c['expected']}`, actual `{c['actual']}`"
                         + (f" — {c['details']}" if c["details"] else ""))
    (REPORTS / "coverage-report.md").write_text("\n".join(lines), encoding="utf-8")

    print(f"[validate] overall={overall} checks={len(checks)} failed={report['checks_failed']}")
    print(f"[validate] coverage: expected={agg['expected_frames']} extracted={agg['extracted_frames']} "
          f"metrics={agg['analyzed_frames']} interpretations={agg['interpreted_frames']} "
          f"audio={agg['audio_intervals_present']}/{agg['audio_intervals_expected']}")
    # 0 = pass, 2 = fail, 3 = incomplete. Never report an unfinished corpus as success.
    return 0 if overall == "pass" else (3 if overall == "incomplete" else 2)


if __name__ == "__main__":
    import sys
    sys.exit(main())
