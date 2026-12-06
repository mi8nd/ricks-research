#!/usr/bin/env python
"""Stage 7 - AI interpretation of every original source frame.

Coverage model
--------------
Every *original* frame in `frames.manifest.jsonl` gets exactly one interpretation record,
addressed by `<video_id>_S<index>`. The canonical 30 fps timeline references those source
frames; each record lists the canonical indices (`canonical_indices`) that display it. That
covers both requirements at once:

  * every original frame is interpreted (including 60 fps sources, where the 30 fps grid
    cannot address odd frames);
  * every canonical 30 fps position resolves to an interpretation through its source-frame
    link.

Input handling
--------------
The provider is sent a downscaled JPEG (default max width 720), never the full PNG. The
record states exactly what was sent (`image_sent`), so no claim is ever made that the model
saw full resolution.

Reliability
-----------
A batch is accepted only if the response is a JSON array containing one object for every
requested frame ID (matched by ID, not by position), with all required keys, a numeric
confidence in [0,1] and a non-degenerate description. A failed batch is split in half and
retried, down to single frames; permanent failures go to `failures.jsonl` and the run
continues. Completed IDs are read back on restart, so the job is resumable.

Provider
--------
Google AI Studio free tier, model `google/gemini-3.5-flash-lite`, called directly over
the generativelanguage REST API (no OpenCode CLI wrapper, which would add agent-loop
requests). The free tier was verified by the provider metric
`generate_content_free_tier_requests, limit: 15`. Pacing, batching, and retry settings
live in `config/settings.json` under `ai_interpretation`; every record names the
provider, transport, and model actually used.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cv2

# Resource policy: two physical cores, so keep OpenCV single-threaded per worker.
cv2.setNumThreads(1)

CODE_ROOT = Path(__file__).resolve().parents[2]
# RESEARCH_DATA_ROOT lets the same code run against the sandbox fixture without touching
# real research data. An empty value is treated as unset. Settings always come from the
# code tree.
_data_env = os.environ.get("RESEARCH_DATA_ROOT", "").strip()
DATA_ROOT = Path(_data_env) if _data_env else CODE_ROOT
SETTINGS = json.loads((CODE_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
FRAMES = DATA_ROOT / "research" / "extracted-frames"
OUT = DATA_ROOT / "research" / "frame-interpretations"
INPUT_CACHE = DATA_ROOT / "research" / "ai-input-cache"
OPENCODE_BIN = Path.home() / "AppData" / "Roaming" / "npm" / "opencode.cmd"
AUTH_FILE = Path.home() / ".local/share/opencode/auth.json"

AI = SETTINGS["ai_interpretation"]
MODEL = AI["model"]
BATCH = int(AI["frames_per_request"])
WORKERS = int(AI.get("workers", 3))
MAX_RETRIES = int(AI["max_retries"])
TIMEOUT = int(AI["request_timeout_seconds"])
MAX_W = int(AI.get("image_max_width", 720))
JPEG_Q = int(AI.get("jpeg_quality", 88))

# Direct REST transport. The OpenCode CLI wraps each call in an agent loop that issues
# several model requests and adds a large system prompt, which multiplies quota use. A
# direct generateContent call is exactly one request per batch and reports real tokens.
API_MODE = AI.get("transport", "rest") == "rest"
API_MODEL = MODEL.split("/", 1)[-1] if "/" in MODEL else MODEL
API_BASE = AI.get("api_base", "https://generativelanguage.googleapis.com/v1beta")
API_KEY = ""
if API_MODE:
    # GitHub Actions (and the cloud bundle) pass the key in the environment so the
    # machine never needs a copy of the OpenCode auth file. Local runs fall back to it.
    API_KEY = os.environ.get("GOOGLE_API_KEY", "").strip()
    if not API_KEY:
        API_KEY = json.loads(AUTH_FILE.read_text(encoding="utf-8"))["google"]["key"]
API_URL = f"{API_BASE}/models/{API_MODEL}:generateContent?key={API_KEY}"

REQUIRED_KEYS = [
    "scene_description", "character_count", "characters", "objects", "environment",
    "lighting_appearance", "shadow_appearance", "composition", "foreground_background",
    "visual_effects", "narrative_purpose", "continuity_with_previous", "confidence",
    "uncertainty",
]

PROMPT = """Return ONLY a JSON array with exactly {n} objects, one per image, in the same \
order as the images. No prose, no markdown, no code fence, no explanation. The first character \
of your reply must be "[" and the last must be "]".

Each object must contain exactly these keys, with these meanings:
- "frame_id": echo the provided frame id exactly
- "scene_description": complete literal description of what is visible
- "character_count": integer count of visible characters
- "characters": array of {{"id","appearance","pose","facial_expression","body_orientation","action"}}
- "objects": array of {{"name","position","description"}}
- "environment": setting, background, props
- "lighting_appearance": light direction, softness, colour cast as it appears
- "shadow_appearance": shadows or their absence
- "composition": framing, subject placement, negative space
- "foreground_background": depth layering as it appears
- "visual_effects": motion lines, impact frames, squash/stretch, glow, text overlays, or "none visible"
- "narrative_purpose": what this frame does in the story, if inferable
- "continuity_with_previous": what changed versus the previous image in this batch
- "confidence": number from 0.0 to 1.0
- "uncertainty": what you cannot determine from the image

Describe only what is visible; do not invent context. If an image is unreadable, say so in \
"uncertainty" and set "confidence" to 0.

Frame IDs in order: {ids}
"""

write_lock = threading.Lock()
gate_lock = threading.Lock()
gate_state = {"cooldown_until": 0.0, "consecutive_infra": 0}
# A provider-wide 503 spike can last tens of minutes. Abandoning a batch during one
# only moves the same outage to the next video (and burns an extraction), so a batch
# keeps retrying until the run-level guard below or the deadline stops it. This
# counter is only a last-resort safety net for a single pathologically bad batch.
MAX_INFRA_RETRIES = 1000

# Run-level circuit breaker. A recoverable outage is retried a bounded number of times; a
# non-recoverable condition (quota exhausted, bad credentials, unknown model) or too many
# consecutive outages abort the whole run with a non-zero exit code. This is what prevents
# the job from looping all night against a dead provider.
ABORT = threading.Event()
ABORT_REASON = {"text": ""}
RUN_INFRA_FAILURES = {"n": 0}
LAST_SUCCESS = {"t": time.time()}
# Fail-stop without giving up on a transient outage: abort only after no request has
# succeeded for this long. A shorter limit killed a GitHub run after 22 minutes of
# 503s; the 310-minute deadline is the other hard stop.
OUTAGE_ABORT_SECONDS = 45 * 60

# Graceful time limit. GitHub-hosted jobs are killed after 6 hours, so the runner
# asks for a deadline and the interpreter stops scheduling new batches in time to
# flush what it already has. Unlike ABORT this is not an error: completed records
# are valid and the next run resumes from them.
STOP = threading.Event()
DEADLINE = {"t": 0.0}


def deadline_reached() -> bool:
    return bool(DEADLINE["t"]) and time.time() >= DEADLINE["t"]

FATAL_PATTERNS = (
    "free-limit",
    "freeusagelimiterror",
    "free usage limit",
    "insufficient",
    "unauthorized",
    "invalid api key",
    "model not found",
    "does not exist",
)

# A per-minute quota is recoverable; a daily/monthly exhaustion is not, so we abort rather
# than sleep for hours. Gemini reports either "Please retry in 35.3s" or, for a daily cap,
# "Please retry in 18h45m19.9s" plus a RetryInfo detail with "retryDelay": "67519s".
RETRY_RE = re.compile(
    r"retry in (?:(\d+)h)?(?:(\d+)m)?([0-9.]+)\s*s", re.IGNORECASE)
RETRY_DELAY_RE = re.compile(r'"retryDelay"\s*:\s*"([0-9.]+)s"', re.IGNORECASE)
DAILY_QUOTA_SECONDS = 1800


def set_abort(reason: str) -> None:
    with gate_lock:
        if not ABORT.is_set():
            ABORT_REASON["text"] = reason
            ABORT.set()


def wait_for_gate() -> bool:
    """Shared cooldown. Returns False if the run has been aborted."""
    while True:
        if ABORT.is_set() or STOP.is_set():
            return False
        with gate_lock:
            wait = gate_state["cooldown_until"] - time.time()
        if wait <= 0:
            return True
        # never sleep past an abort signal
        end = time.time() + min(wait, 5.0)
        while time.time() < end:
            if ABORT.is_set() or STOP.is_set():
                return False
            time.sleep(min(0.5, max(0.0, end - time.time())))


def note_infra_failure(retry_after: float | None = None) -> float:
    with gate_lock:
        gate_state["consecutive_infra"] += 1
        n = gate_state["consecutive_infra"]
        backoff = float(min(120, 10 * (2 ** min(n - 1, 3))))
        if retry_after:
            backoff = max(backoff, min(float(retry_after) + 2.0, 300.0))
        gate_state["cooldown_until"] = max(gate_state["cooldown_until"], time.time() + backoff)
        return backoff


def note_success() -> None:
    with gate_lock:
        gate_state["consecutive_infra"] = 0
        # A success proves the provider is alive, so the run-level outage clock resets.
        RUN_INFRA_FAILURES["n"] = 0
        LAST_SUCCESS["t"] = time.time()


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def key_fingerprint(key: str) -> str:
    """Identify the API key a quota marker belongs to, without storing the key."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16] if key else ""


def write_quota_marker(detail: str) -> None:
    """Persist a cross-process stop so 20 videos do not each retry an exhausted quota."""
    retry = parse_retry_seconds(detail) or 3600.0
    until = datetime.now(timezone.utc) + timedelta(seconds=retry)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "QUOTA_EXHAUSTED.json").write_text(json.dumps({
        "at_utc": now_utc(),
        "retry_after_seconds": retry,
        "retry_after_utc": until.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "key_fingerprint": key_fingerprint(API_KEY),
        "detail": detail[:1000],
    }, indent=2), encoding="utf-8")


def quota_pause_active() -> bool:
    """True only when the pause applies to the API key this process is using.

    A daily cap is a property of the key's project, so a marker written by key A
    must not stop a run on key B. Older markers carry no fingerprint; those still
    block, because their key is unknown.
    """
    quota_path = OUT / "QUOTA_EXHAUSTED.json"
    if not quota_path.exists():
        return False
    try:
        q = json.loads(quota_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        q = {}
    try:
        until = datetime.strptime(q.get("retry_after_utc", ""), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
    except ValueError:
        until = None
    if not until or until <= datetime.now(timezone.utc):
        quota_path.unlink(missing_ok=True)
        return False
    fp = q.get("key_fingerprint")
    if fp and fp != key_fingerprint(API_KEY):
        print("[ai] quota pause was written by a different API key; "
              "ignoring it and continuing")
        quota_path.unlink(missing_ok=True)
        return False
    print(f"[ai] quota paused until {q['retry_after_utc']}; not calling the provider. "
          f"Delete {quota_path.name} to override.")
    return True


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def repair_trailing_partial(path: Path) -> bool:
    """Cut an unterminated last line left by a hard stop, before appending.

    Without this, the next append would glue a new record onto the partial text and
    make one unparseable line. Returns True if the file was repaired.
    """
    if not path.exists():
        return False
    with path.open("rb+") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        if size == 0:
            return False
        fh.seek(-1, os.SEEK_END)
        if fh.read(1) == b"\n":
            return False
        pos = size
        while pos > 0:
            chunk = min(65536, pos)
            pos -= chunk
            fh.seek(pos)
            block = fh.read(chunk)
            idx = block.rfind(b"\n")
            if idx != -1:
                fh.truncate(pos + idx + 1)
                return True
        fh.truncate(0)
        return True


def load_manifest(vid: str) -> list[dict]:
    p = FRAMES / vid / "frames.manifest.jsonl"
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def load_canonical_map(vid: str) -> dict[int, list[int]]:
    p = FRAMES / vid / "canonical-timeline.jsonl"
    if not p.exists():
        return {}
    out: dict[int, list[int]] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        c = json.loads(line)
        out.setdefault(c["source_frame_index"], []).append(c["canonical_index"])
    return out


def resolve_frame_path(fdir: Path, rec: dict) -> Path:
    """Find the frame file named by the manifest, tolerating a JPEG extraction.

    The canonical manifest names the lossless PNG. A cloud runner that cannot
    store the full-resolution archive extracts the same frame indices at the
    provider width as JPEG, so the same stem with `.jpg` is the input it must
    use. Local runs keep the PNG path unchanged.
    """
    p = fdir / rec["file"]
    if p.exists():
        return p
    alt = p.with_suffix(".jpg")
    if alt.exists():
        return alt
    return p


def prepare_input(frame_path: Path, out_path: Path) -> dict:
    """Downscale once, cache as JPEG, and describe exactly what the model receives."""
    if out_path.exists() and out_path.stat().st_mtime >= frame_path.stat().st_mtime:
        img = cv2.imread(str(out_path))
        if img is not None:
            h, w = img.shape[:2]
            return {"path": str(out_path.relative_to(DATA_ROOT)).replace("\\", "/"),
                    "width": w, "height": h, "format": "jpeg", "quality": JPEG_Q,
                    "sha256": sha256_file(out_path),
                    "source_pixels": None, "note": "cached downscaled copy"}
    img = cv2.imread(str(frame_path))
    if img is None:
        raise RuntimeError(f"unreadable frame: {frame_path}")
    sh, sw = img.shape[:2]
    if frame_path.suffix.lower() in (".jpg", ".jpeg") and sw <= MAX_W:
        # A cloud runner extracts frames at the provider width, so this JPEG is
        # already the exact input. Copy it rather than decoding and re-encoding.
        out_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(frame_path, out_path)
        return {"path": str(out_path.relative_to(DATA_ROOT)).replace("\\", "/"),
                "width": sw, "height": sh, "format": "jpeg", "quality": None,
                "encoder": "ffmpeg mjpeg -q:v 2",
                "sha256": sha256_file(out_path),
                "source_width": sw, "source_height": sh,
                "note": "pre-encoded at provider width; copied without re-encoding"}
    if sw > MAX_W:
        nh = int(round(sh * MAX_W / sw))
        img = cv2.resize(img, (MAX_W, nh), interpolation=cv2.INTER_AREA)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out_path), img, [cv2.IMWRITE_JPEG_QUALITY, JPEG_Q])
    h, w = img.shape[:2]
    return {"path": str(out_path.relative_to(DATA_ROOT)).replace("\\", "/"),
            "width": w, "height": h, "format": "jpeg", "quality": JPEG_Q,
            "sha256": sha256_file(out_path),
            "source_width": sw, "source_height": sh,
            "note": "downscaled copy sent to the vision provider"}


def extract_text(stdout: str) -> tuple[str, float | None]:
    chunks, cost = [], None
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        part = ev.get("part") or {}
        if ev.get("type") == "text" and part.get("text"):
            chunks.append(part["text"])
        if ev.get("type") == "step_finish":
            c = (part.get("cost"))
            if isinstance(c, (int, float)):
                cost = float(c)
    return "\n".join(chunks), cost


def balanced_json(text: str):
    """Extract the first complete JSON array or object from free text."""
    for opener, closer in (("[", "]"), ("{", "}")):
        start = text.find(opener)
        while start != -1:
            depth, in_str, esc = 0, False, False
            for i in range(start, len(text)):
                ch = text[i]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                    continue
                if ch == '"':
                    in_str = True
                elif ch == opener:
                    depth += 1
                elif ch == closer:
                    depth -= 1
                    if depth == 0:
                        try:
                            return json.loads(text[start:i + 1])
                        except json.JSONDecodeError:
                            break
            start = text.find(opener, start + 1)
    return None


def item_error(item: dict, fid: str) -> str | None:
    """Return why one record is unusable, or None if it is valid."""
    absent = [k for k in REQUIRED_KEYS if k not in item]
    if absent:
        return f"{fid}: missing keys {absent}"
    try:
        c = float(item["confidence"])
    except (TypeError, ValueError):
        return f"{fid}: non-numeric confidence"
    if not 0.0 <= c <= 1.0:
        return f"{fid}: confidence out of range ({c})"
    if len(str(item.get("scene_description", "")).strip()) < 20:
        return f"{fid}: degenerate scene_description"
    return None


def parse_response(text: str, ids: list[str]) -> tuple[dict[str, dict], list[str], str]:
    """Return (valid_by_id, missing_ids, hard_error).

    A malformed or absent record for one frame no longer fails the whole batch:
    it is reported in `missing_ids`, and the caller re-requests only those. This
    matters because a single bad frame used to split a 32-frame batch all the way
    down to individual requests (up to 63 requests to isolate 32 frames).
    `hard_error` is set only when the envelope itself is unusable (no JSON, not
    an array, or no valid record at all).
    """
    text = text.strip()
    text = re.sub(r"^```(?:json)?", "", text).strip()
    text = re.sub(r"```$", "", text).strip()
    doc = None
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        doc = balanced_json(text)
    if doc is None:
        return {}, list(ids), f"no JSON found in response (first 120 chars: {text[:120]!r})"
    if isinstance(doc, dict):
        for key in ("frames", "results", "data", "analysis"):
            if isinstance(doc.get(key), list):
                doc = doc[key]
                break
        else:
            doc = [doc]
    if not isinstance(doc, list):
        return {}, list(ids), "response JSON is not an array"

    wanted = set(ids)
    by_id: dict[str, dict] = {}
    reasons: list[str] = []
    for item in doc:
        if not isinstance(item, dict):
            continue
        fid = str(item.get("frame_id", "")).strip()
        if fid not in wanted:
            continue
        why = item_error(item, fid)
        if why:
            reasons.append(why)
            continue
        by_id[fid] = item

    missing = [i for i in ids if i not in by_id]
    if by_id:
        return by_id, missing, ""
    detail = "; ".join(reasons[:3]) or f"no record matching {len(ids)} requested ids"
    return {}, list(ids), detail


PACE_SECONDS = 60.0 / float(AI.get("requests_per_minute", 6))
pace_lock = threading.Lock()
pace_state = {"last_start": 0.0}

RESET_RE = re.compile(r'"quotaResetDelay"\s*:\s*"([0-9.]+)s"', re.IGNORECASE)


def parse_retry_seconds(body: str) -> float | None:
    """Read the provider's retry hint, including `18h45m19.9s` and RetryInfo."""
    m = RETRY_DELAY_RE.search(body)
    if m:
        return float(m.group(1))
    m = RETRY_RE.search(body)
    if m:
        hours = int(m.group(1) or 0)
        minutes = int(m.group(2) or 0)
        return hours * 3600 + minutes * 60 + float(m.group(3))
    m = RESET_RE.search(body)
    return float(m.group(1)) if m else None


def pace_request() -> bool:
    """Space request starts to stay under the provider's per-minute quota."""
    while True:
        if ABORT.is_set():
            return False
        with pace_lock:
            wait = pace_state["last_start"] + PACE_SECONDS - time.time()
            if wait <= 0:
                pace_state["last_start"] = time.time()
                return True
        time.sleep(min(wait, 1.0))


def call_provider(frames: list[dict]) -> tuple[list[dict] | None, str, float | None, str, dict | None]:
    """One direct generateContent request.

    Returns (parsed, error, cost, kind, usage). kind is 'ok', 'parse', 'infra' or 'fatal'.
    The images are sent inline as the same cached JPEGs recorded in `image_sent`.
    """
    ids = [f["source_frame_id"] for f in frames]
    prompt = PROMPT.format(n=len(frames), ids="\n".join(f"- {i}" for i in ids))
    parts: list[dict] = [{"text": prompt}]
    for f in frames:
        data = base64.b64encode(Path(f["input_path"]).read_bytes()).decode("ascii")
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": data}})
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": 0.15,
            "topP": 0.9,
            "maxOutputTokens": int(AI.get("max_output_tokens", 8192)),
            "responseMimeType": "application/json",
        },
    }
    if not pace_request():
        return None, "run aborted before request", None, "infra", None
    req = urllib.request.Request(
        API_URL, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        detail = f"HTTP {exc.code}: {body[:1500]}"
        retry = parse_retry_seconds(body)
        if exc.code == 429:
            if retry and retry > DAILY_QUOTA_SECONDS:
                return None, detail, None, "fatal", None
            return None, detail, None, "infra", None
        if exc.code in (400, 401, 403, 404):
            return None, detail, None, "fatal", None
        return None, detail, None, "infra", None
    except Exception as exc:  # network, timeout, TLS
        return None, f"{type(exc).__name__}: {exc}", None, "infra", None

    try:
        doc = json.loads(raw)
    except json.JSONDecodeError:
        return None, f"non-JSON API envelope: {raw[:300]}", None, "infra", None
    usage = doc.get("usageMetadata") or {}
    candidates = doc.get("candidates") or []
    text = ""
    finish = None
    if candidates:
        finish = candidates[0].get("finishReason")
        for part in candidates[0].get("content", {}).get("parts", []):
            if part.get("text") and not part.get("thought"):
                text += part["text"]
    if not text.strip():
        return None, f"empty text (finishReason={finish})", 0.0, "infra", usage
    parsed, missing, err = parse_response(text, ids)
    if not parsed:
        return None, f"{err} (finishReason={finish})", 0.0, "parse", usage
    if missing:
        return (list(parsed.values()),
                f"partial: {len(missing)} of {len(ids)} records unusable", 0.0,
                "partial", usage)
    return [parsed[i] for i in ids], "", 0.0, "ok", usage


def interpret_with_split(frames: list[dict]) -> list[tuple[list[dict], float | None, dict | None]]:
    """Return [(frame/object pairs, cost, usage)] for successful sub-batches.

    Infrastructure failures (provider down, rate limited, empty response) trigger a shared
    exponential cooldown and are retried; they never cause a batch to be split, because
    splitting would multiply requests against an unavailable service. A malformed
    response is retried; if some records are usable, they are kept and only the missing
    frames are re-requested, so one bad frame no longer costs a full recursive split.
    """
    if not frames:
        return []
    parse_failures = 0
    infra_failures = 0
    last = ""
    while True:
        if ABORT.is_set():
            return []
        if deadline_reached():
            STOP.set()
            return []
        if not wait_for_gate():
            return []
        try:
            parsed, err, cost, kind, usage = call_provider(frames)
        except Exception as exc:
            parsed, err, cost, kind, usage = None, f"{type(exc).__name__}: {exc}", None, "infra", None

        if kind == "ok" and parsed:
            note_success()
            return [(list(zip(frames, parsed)), cost, usage)]

        if kind == "partial" and parsed:
            # Keep the good records and re-request only the unusable ones. The
            # provider is alive, so this also resets the outage clock.
            note_success()
            by_id = {str(item.get("frame_id", "")): item for item in parsed}
            pairs = [(f, by_id[f["source_frame_id"]]) for f in frames
                     if f["source_frame_id"] in by_id]
            rest = [f for f in frames if f["source_frame_id"] not in by_id]
            print(f"    partial response: kept {len(pairs)}/{len(frames)}, "
                  f"re-requesting {len(rest)}", flush=True)
            results = [(pairs, cost, usage)] if pairs else []
            if rest:
                results += interpret_with_split(rest)
            return results

        last = err
        if kind == "fatal":
            low = err.lower()
            if any(k in low for k in ("quota", "rate-limit", "rate limit", "429")):
                write_quota_marker(err)
            set_abort(f"non-recoverable provider error: {err[:300]}")
            print(f"    ABORT: {err[:200]}")
            return []
        if kind == "infra":
            infra_failures += 1
            RUN_INFRA_FAILURES["n"] += 1
            backoff = note_infra_failure(parse_retry_seconds(err))
            down = int(time.time() - LAST_SUCCESS["t"])
            print(f"    provider unavailable ({err[:90]}); cooling down {backoff:.0f}s "
                  f"[batch {infra_failures}/{MAX_INFRA_RETRIES}, "
                  f"run {RUN_INFRA_FAILURES['n']}, no success for {down}s]")
            if down >= OUTAGE_ABORT_SECONDS:
                set_abort(f"provider failed for {OUTAGE_ABORT_SECONDS // 60} min "
                          f"without a success: {err[:300]}")
                return []
            if infra_failures >= MAX_INFRA_RETRIES:
                print(f"    batch gave up after {infra_failures} attempts; these frame ids "
                      f"will be retried on the next run")
                return []
            continue

        parse_failures += 1
        if parse_failures < MAX_RETRIES:
            time.sleep(2 * parse_failures)
            continue
        break

    if len(frames) > 1:
        mid = len(frames) // 2
        return (interpret_with_split(frames[:mid])
                + interpret_with_split(frames[mid:]))
    print(f"    permanent failure for {frames[0]['source_frame_id']}: {last[:160]}")
    return []


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage 7 AI frame interpretation")
    ap.add_argument("--video", required=True)
    ap.add_argument("--batch", type=int, default=BATCH)
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--limit-batches", type=int, default=0)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--max-runtime-minutes", type=int, default=0,
                    help="stop scheduling new batches after N minutes (0 = no limit); "
                         "completed records are kept and the next run resumes")
    args = ap.parse_args()

    if args.max_runtime_minutes and args.max_runtime_minutes > 0:
        DEADLINE["t"] = time.time() + args.max_runtime_minutes * 60
        print(f"[ai] runtime limit: {args.max_runtime_minutes} min "
              f"(stops scheduling at {datetime.now(timezone.utc).strftime('%H:%M:%SZ')} "
              f"+ {args.max_runtime_minutes}m)")

    vid = args.video
    fdir = FRAMES / vid
    if not (fdir / "frames.manifest.jsonl").exists():
        raise SystemExit(f"missing manifest for {vid}")

    manifest = load_manifest(vid)
    canon_map = load_canonical_map(vid)
    OUT.mkdir(parents=True, exist_ok=True)
    out_path = OUT / f"{vid}.interpretations.jsonl"
    fail_path = OUT / f"{vid}.failures.jsonl"

    if quota_pause_active():
        return 3

    if repair_trailing_partial(out_path):
        print(f"[ai] {vid}: repaired a partial trailing line in {out_path.name}")
    repair_trailing_partial(fail_path)

    done: set[str] = set()
    if out_path.exists():
        for line in out_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    done.add(json.loads(line)["frame_id"])
                except (json.JSONDecodeError, KeyError):
                    continue
    todo = [m for m in manifest if m["source_frame_id"] not in done]
    if args.start:
        todo = todo[args.start:]
    if not todo:
        print(f"[ai] {vid}: all {len(manifest)} source frames already interpreted")
        return
    print(f"[ai] {vid}: {len(done)} done, {len(todo)} to do, batch={args.batch}, "
          f"workers={args.workers}")

    # Prepare (and cache) the exact downscaled inputs lazily, one batch at a time.
    # The first API call then starts in seconds instead of after re-encoding every
    # PNG, and preparation overlaps with network waits in the worker threads.
    # Cached JPEGs are reused on resume, so this only reads a PNG once.
    cache_dir = INPUT_CACHE / vid
    cache_dir.mkdir(parents=True, exist_ok=True)
    prep_lock = threading.Lock()
    prep_state = {"done": 0, "total": len(todo)}

    def prepare_meta(m: dict) -> dict:
        frame_path = resolve_frame_path(fdir, m)
        out_jpeg = cache_dir / f"{m['source_frame_id']}.jpg"
        meta = {**m,
                "input_path": str(out_jpeg),
                "image_sent": prepare_input(frame_path, out_jpeg)}
        with prep_lock:
            prep_state["done"] += 1
            n = prep_state["done"]
            if n % 200 == 0 or n == prep_state["total"]:
                print(f"  [{vid}] prepared {n}/{prep_state['total']} inputs "
                      f"({MAX_W}px JPEG q{JPEG_Q})")
        return meta

    batches = [todo[i:i + args.batch] for i in range(0, len(todo), args.batch)]
    if args.limit_batches:
        batches = batches[: args.limit_batches]

    t0 = time.time()
    ok_frames = 0
    ok_batches = 0
    total_cost = 0.0
    failures = 0
    prompt_sha = sha256_bytes(PROMPT.encode("utf-8"))

    def handle(batch: list[dict]) -> None:
        nonlocal ok_frames, ok_batches, total_cost, failures
        if ABORT.is_set():
            return
        if deadline_reached():
            STOP.set()
            return
        batch = [prepare_meta(m) for m in batch]
        results = interpret_with_split(batch)
        if not results and STOP.is_set():
            return
        if not results:
            with write_lock:
                failures += len(batch)
                with fail_path.open("a", encoding="utf-8") as ffh:
                    ffh.write(json.dumps({
                        "video_id": vid,
                        "frame_ids": [b["source_frame_id"] for b in batch],
                        "error": "all retries and splits failed",
                        "at_utc": now_utc(),
                    }) + "\n")
            return
        lines = []
        for pairs, cost, usage in results:
            if cost is not None:
                total_cost += cost
            for meta, item in pairs:
                rec = {
                    "frame_id": meta["source_frame_id"],
                    "source_frame_index": meta["source_frame_index"],
                    "time_seconds": meta.get("pts_time"),
                    "pts_time": meta.get("pts_time"),
                    "canonical_indices": canon_map.get(meta["source_frame_index"], []),
                    "source": "ai_interpretation",
                    "provider": "google",
                    "transport": "generativelanguage REST v1beta",
                    "model": MODEL,
                    "interpreted_at_utc": now_utc(),
                    "batch_size": len(pairs),
                    "prompt_sha256": prompt_sha,
                    "image_sent": meta["image_sent"],
                    "provider_reported_cost_usd": cost,
                    "provider_usage": usage,
                    **{k: item[k] for k in REQUIRED_KEYS},
                }
                if "frame_id" in item and item["frame_id"] != meta["source_frame_id"]:
                    rec["frame_id_echo_mismatch"] = item["frame_id"]
                lines.append(json.dumps(rec, ensure_ascii=False))
        with write_lock:
            with out_path.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
                fh.flush()
            ok_frames += len(lines)
            ok_batches += 1

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(handle, b): b for b in batches}
        for i, fut in enumerate(concurrent.futures.as_completed(futures), 1):
            fut.result()
            if i % 5 == 0 or i == len(batches):
                elapsed = time.time() - t0
                rate = ok_frames / max(elapsed, 1e-6)
                eta = (len(batches) - i) * elapsed / max(i, 1)
                print(f"  [{vid}] {i}/{len(batches)} batches, {ok_frames} frames, "
                      f"{rate*60:.0f} frames/min, eta {eta/60:.0f} min")

    print(f"[ai] {vid}: wrote {ok_frames} interpretations in {(time.time()-t0)/60:.1f} min, "
          f"{failures} permanently failed frames, reported cost ${total_cost:.4f}")
    if failures:
        print(f"[ai] {vid}: see {fail_path.name}; re-run to retry failed ids")
    if ABORT.is_set():
        print(f"[ai] ABORTED after {ok_frames} frames: {ABORT_REASON['text']}")
        print("[ai] completed records are saved; fix the cause and re-run, it resumes by id.")
        if quota_path.exists():
            print("[ai] daily quota exhausted; the next window resumes from these records")
            return 3
        return 2
    if STOP.is_set():
        print(f"[ai] {vid}: runtime limit reached after {ok_frames} frames; "
              f"completed records are saved and the next run resumes")
        return 6
    return 0


if __name__ == "__main__":
    sys.exit(main())

