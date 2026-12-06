# PROJECT_MAP.md — RICKS CLIPS Exhaustive Video Research System

> **This file is the single source of truth for the research project.**
> Every architectural decision, path convention, identifier scheme, and pipeline-state
> claim must be recorded here before it is relied upon. If reality and this document
> disagree, the document is corrected first, then the code.

---

## 0. Authorization state

| Flag | Value | Meaning |
|---|---|---|
| `DEMO_AUTHORIZED` | **false** | No animation demo may be created. |
| `ANIMATION_PRODUCTION_UNLOCKED` | **false** | No production directory may exist. |
| `RESEARCH_COMPLETE` | **true** | Validation passed; the research corpus is complete and verified. |
| `FINAL_APPROVAL_GATE_PASSED` | **false** | Requires explicit user approval after research delivery. |

This project is **research only**. Phase 19 of the brief forbids any transition into
animation production without explicit, personal user approval.

---

## 1. Purpose

Build a reproducible, fully-covered research dataset over the 20 highest-viewed
YouTube Shorts of `https://www.youtube.com/@RicksClips3000`, at three linked
granularities:

1. **Every original source frame** (native frame rate, native resolution).
2. **Every canonical 30 FPS timeline position** (1/30 s grid, linked to source frames).
3. **Every audio interval** corresponding to each canonical position (33.333 ms).

The output is a validated JSON knowledge base that describes the reference channel's
visual, motion, audio and narrative technique with traceable evidence.

---

## 2. Environment (measured, Stage 1)

Measured on 2026-11-25. Values are observations, not assumptions.

| Item | Measured value |
|---|---|
| OS | Windows 11 Pro (HP ProBook 640 G2) |
| CPU | Intel Core i5-6300U — 2 physical cores, 4 logical, 2.40 GHz base / 2.496 GHz max |
| RAM | 8,464,728,064 bytes total (7.88 GiB) |
| GPU | Intel HD Graphics 520 (no CUDA) |
| Python | 3.14.5 (`C:\Python314\python.exe`), venv at `research-project\.venv` |
| numpy / opencv / scipy | 2.5.5 / 5.1.0 (headless) / 1.18.1 |
| librosa / soundfile / jsonschema | 1.0.1 / 0.14.0 / 4.26.0 |
| FFmpeg | 8.0.1-full_build (gyan.dev), build includes libx264, libx265, libvpx, libsvtav1, whisper, chromaprint |
| yt-dlp | 2026.08.19 |
| Node | v24.19.0 |

### Disk inventory (measured)

| Drive | Used | Free |
|---|---|---|
| C: | 172.20 GB | 64.50 GB |
| D: | 101.40 GB | **220.40 GB** |
| E: | 9.50 GB | 76.60 GB |

**Decision:** all research artifacts live on `D:` under `D:\web-design\YT_PROJECT`.
D: has the most free space and is the project drive. *(Subject to user confirmation —
see §13 open questions.)*

### Resource policy for this hardware

- Exactly **one** FFmpeg decode process at a time (2 physical cores; parallel decoders
  would thrash). Benchmark before any change.
- Computer-vision workers: `cv2.setNumThreads(1)` and `OMP_NUM_THREADS=1`; parallelise
  across *videos/files* with at most 2 worker processes.
- Frames are streamed from an FFmpeg pipe in bounded chunks; **no full-video frame
  arrays in RAM**. Hard ceiling per worker: 512 MiB.
- All large results written incrementally (JSONL append + periodic checkpoint), then
  compacted. Never hold a whole video's metrics in memory.
- Resumable at video, frame-range and batch granularity via checkpoint files.

---

## 3. Model / capability findings (Stage 1)

Measured via the OpenCode model catalogue on 2026-11-25.

| Capability | Availability |
|---|---|
| Text reasoning (current model) | `opencode/deepseek-v4.1-flash-free` — **no verified image input** |
| Image **generation** models | 7 listed (MiniMax H3, Nano Banana 2.1/Lite/Pro, GPT Image 2.5, Grok Imagine 2) — generation only, **not** analysis |
| Candidate **vision-language** analysis models | `opencode/nemotron-3.5-super-vl-free` (free, VL), plus paid Gemini/Claude/GPT families |
| Paid services | **NOT AUTHORIZED.** `DEMO_AUTHORIZED=false`; no paid call may be made without explicit approval |

**Rule:** DeepSeek V4.1 Flash Free must never be described as having analysed an image.
AI frame interpretation runs only through a *verified* vision provider, and the provider
identifier is written into every interpretation record.

### Vision capability verification (measured, not assumed)

Probe design (`tools/ai-frame-analysis/vision_capability_test.py`): render an image
containing a randomly generated 12-character token from an ambiguity-free alphabet
(`ABCDEFGHJKLMNPQRTUVWXY2346789`), three randomly coloured/positioned shapes, and a random
background. A text-only model cannot guess the token.

| Probe | Truth token | Model read | Result |
|---|---|---|---|
| seed 4821 | `24UC-OHHS-0X9A` | `24UC-0HHS-0X9A` | 11/12 chars; shapes, colours and background all correct; single O↔0 glyph ambiguity |
| seed 90317 | `H78G-KMGH-6UW4` | `H78G-KMGH-6UW4` | **exact match** |

**VERDICT: `opencode/nemotron-3.5-super-vl-free` has verified image input.** It is free
($0 input/output, measured `cost:0` in the step-finish record) and runs through
`opencode run --model ... --file <png> --format json`.

Measured cost per single-image request: ~10.8k input tokens, ~10–17 s wall clock.
At 4–6 frames per request this implies roughly 4,000–6,000 requests and ~17–22 hours of
wall-clock time for 24k canonical frames — feasible, but it must be run as a resumable
background job, not in one sitting.

### RESOLVED - free vision engine found (measured 2026-12-02)

The OpenCode-hosted `nemotron-3.5-super-vl-free` model hit a hard rolling free-usage cap
(HTTP 429 `provider.free-limit`, `retryAfterMs` ≈ 5 h). It is **abandoned** and will not be
used again for this project.

The stored Google AI Studio key is a genuine **free-tier** key. This was proven, not assumed:
a 12-request burst returned HTTP 429 with the verbatim metric

```
generativelanguage.googleapis.com/generate_content_free_tier_requests,
limit: 15, model: gemini-3.5-flash-lite,
description: Generate content requests per minute limit exceeded on Free Tier
```

Evidence saved at `logs/vision-capability/gemini-free-tier-proof.txt`. A live vision probe on
a real frame returned a correct description, so image input works.

Chosen engine: `google/gemini-3.5-flash-lite`, $0, 15 requests/minute cap. We pace at
**6 requests/minute** to leave headroom, 16 frames per request, 2 workers. The OpenCode
`cost` field (~$0.003/request) is a price *estimate*, not a charge; no billing is attached.

Consequence: the full pass is 37,950 / 16 = **2,372 requests**, roughly 6.6 h of wall clock at
6 rpm. The free tier also has an unpublished daily request cap; if it is hit, the stage
aborts with a clear message (never sleeps for hours) and resumes by frame id on the next run.

Earlier nemotron finding, retained for the record:

After roughly 50–100 successful requests during capability and batching tests, the free
provider stopped serving and returned a real error, captured verbatim from
`opencode run --model opencode/nemotron-3.5-super-vl-free`:

```json
{"type":"error","error":{"type":"provider.free-limit",
 "message":"Free usage limit reached. Connect a provider or subscribe to OpenCode Go to keep going, or switch models.",
 "status":429,
 "response":{"body":"{\"type\":\"error\",\"error\":{\"type\":\"FreeUsageLimitError\", ...}}"},
 "retryAfterMs":18689000}}
```

No AI interpretation record may be fabricated or inferred to fill a gap. If the AI pass
cannot run, the master JSON must report `ai_interpretation: "unavailable"` with the reason.

---

## 4. Directory contract

```
research-project/
├── PROJECT_MAP.md              # this file — source of truth
├── README.md
├── config/
│   ├── settings.json           # runtime config, limits, paths
│   ├── analysis-schema.json    # JSON Schema for the knowledge base
│   └── channel-config.json     # channel identity + selection rules
├── .opencode/agents/           # agent role definitions (7 files)
├── research/
│   ├── channel-inventory/      # full inventory + ranking snapshots
│   ├── selected-videos/        # the chosen 20 + selection rationale
│   ├── original-media/         # authorized source media (never deleted)
│   ├── metadata/               # ffprobe + YouTube metadata per video
│   ├── extracted-frames/       # lossless original frames per video
│   ├── contact-sheets/         # navigation sheets (never a substitute for frame data)
│   ├── extracted-audio/        # unmodified-timing audio per video
│   ├── frame-metrics/          # numeric per-frame analysis (JSONL)
│   ├── frame-interpretations/  # AI per-frame interpretation (JSONL)
│   ├── motion-analysis/        # camera/scene motion per frame pair
│   ├── storytelling/           # narrative stage segmentation
│   ├── video-reports/          # one consolidated report per video
│   └── cross-video-analysis/   # comparative statistics
├── knowledge-base/
│   ├── ricks_clips_style_bible.json
│   ├── schema.json
│   ├── analysis-manifest.json
│   └── validation-report.json
├── tools/                      # pipeline stages (see §6)
├── reports/
└── logs/
```

**Forbidden:** a `production/` or `animation/` directory. Must not be created.

---

## 5. Identifier scheme (stable, collision-free)

| Entity | Pattern | Example |
|---|---|---|
| Video | YouTube 11-char ID | `RVnC1DSfK30` |
| Original source frame | `<videoId>_S<6-digit index>` | `RVnC1DSfK30_S000123` |
| Canonical timeline position | `<videoId>_C<6-digit index>` | `RVnC1DSfK30_C000123` |
| Audio interval | `<videoId>_A<6-digit index>` | `RVnC1DSfK30_A000123` |
| Frame pair (motion) | `<videoId>_S<a>__S<b>` | `RVnC1DSfK30_S000122__S000123` |
| Contact sheet | `<videoId>_CS<index>_<kind>` | `RVnC1DSfK30_CS003_camera` |
| Story stage | `<videoId>_ST<2-digit>` | `RVnC1DSfK30_ST03` |

Canonical index `n` covers the half-open interval `[n/30, (n+1)/30)` seconds.

**Linking rule.** A canonical position resolves to a source frame by
`source_pts <= canonical_time < next_source_pts`. Repeated canonical positions carry
`sample_kind = "duplicated"` and `duplicate_of` = the canonical index of the first
position using that source frame. Interpolation is forbidden: a canonical position never
invents a source observation.

---

## 6. Pipeline stages → tools

| Stage | Tool path | Output |
|---|---|---|
| 3 — inventory & ranking | `tools/channel-inventory/inventory.py` | `research/channel-inventory/*` |
| 3b — selection | `tools/channel-inventory/select.py` | `research/selected-videos/*` |
| 4 — media inspection | `tools/video-inspection/inspect.py` | `research/metadata/*` |
| 4b — frame extraction | `tools/frame-extraction/extract_frames.py` | `research/extracted-frames/*` |
| 4c — audio extraction | `tools/audio-analysis/extract_audio.py` | `research/extracted-audio/*` |
| 5 — contact sheets | `tools/contact-sheets/make_sheets.py` | `research/contact-sheets/*` |
| 6 — computer vision | `tools/computer-vision/analyze_frames.py` | `research/frame-metrics/*` |
| 7 — AI interpretation | `tools/ai-frame-analysis/` | `research/frame-interpretations/*` |
| 8 — audio analysis | `tools/audio-analysis/` | per-video audio metrics |
| 9 — motion analysis | `tools/motion-analysis/` | `research/motion-analysis/*` |
| 10 — storytelling | `tools/storytelling-analysis/` | `research/storytelling/*` |
| 11 — cross-video | `tools/json-builder/cross_video.py` | `research/cross-video-analysis/*` |
| 12 — master JSON | `tools/json-builder/build_master.py` | `knowledge-base/*` |
| 13 - validation | `tools/quality-control/validate.py` | `knowledge-base/validation-report.json` |
| live progress / health | `tools/quality-control/progress.py` | `reports/progress.md`, `reports/progress.json`, `reports/health-report.json` |
| overnight quota runner | `tools/quality-control/overnight.py` (via `overnight.ps1`) | `logs/overnight.log`; resumes AI at the recorded reset, zero requests while paused |
| unit tests | `tests/` | `python -m unittest discover -s tests -v` |

---

## 7. Data-integrity rules

1. **Never delete** source media, frames, audio, metrics or interpretations.
2. **Never overwrite** a verified JSONL shard. Writes are append-only; a re-run either
   resumes or writes a *new* shard with an incrementing attempt number.
3. Every artifact has a SHA-256 recorded in `knowledge-base/analysis-manifest.json`.
4. Every measurement record carries `method` and, where applicable, `confidence` and
   `units`. Estimates derived from rendered pixels must never be labelled as physical
   light measurements.
5. AI interpretations are segregated from objective measurements (`source` field:
   `"measured"` vs `"ai_interpretation"`).
6. Missing data is recorded explicitly as `status: "unavailable"` with a reason. Silent
   gaps are a validation failure.
7. Exactly one interpretation record exists per source frame id. If duplicates are found,
   the first record is kept, the complete original file and every later duplicate are
   copied to `research/frame-interpretations/_duplicates/`, and only then is the canonical
   file atomically rewritten. Duplicates are never deleted silently.

---

## 8. Evidence-class taxonomy (used in the knowledge base)

| Class | Definition |
|---|---|
| `measured` | Deterministic computation over decoded pixels/audio samples. |
| `statistical` | Aggregate over ≥3 videos (mean/median/percentile/frequency). |
| `ai_interpretation` | Vision-model description of an actual frame. |
| `hypothesis` | Researcher inference not established by measurement. |
| `production_rule` | Reusable guideline, must cite video IDs + timestamps + frame IDs. |

View counts alone never establish causation. No claim of causation is permitted.

---

## 9. Storage budget policy

Before large-scale extraction, storage is estimated from a *measured representative
video* and compared to free space with a 25 % safety margin. If the estimate does not
fit, processing stops and the user is asked to choose a location. Storage decisions and
their measurements are recorded in §13 below as they are made.

---

## 10. Current pipeline state

> Updated 2026-12-04. Live per-video counts and ETA are in `reports/progress.md`
> (regenerate with `.\progress.ps1`); this table is the stage-level summary.

| Stage | State | Evidence |
|---|---|---|
| 1 Workspace/hardware/storage/models | **COMPLETE** | this document §2, §3 |
| 2 Architecture docs | **COMPLETE** | this document |
| 3 Inventory + ranking | **COMPLETE** | 155 Shorts; `top20-ranking.json`; `analysis-selection.json` has 20 videos (`RVnC1DSfK30` replaced by `WbRdDyaPuAU`) |
| 4 Media inspection + frame/audio extraction | **COMPLETE** | 20/20 inspected; 38,912 source frames; 35,920 canonical positions; 20/20 audio tracks extracted |
| 5 Contact sheets | **COMPLETE** | 35,920/35,920 canonical positions |
| 6 Computer-vision metrics | **COMPLETE** | 38,912/38,912 source frames |
| 7 AI interpretation | **COMPLETE** | 38,912/38,912 source frames (all 20 videos) |
| 8 Audio analysis | **COMPLETE** | 20/20 videos |
| 9 Motion analysis | **COMPLETE** | 20/20 videos |
| 10 Storytelling analysis | **COMPLETE** | 20/20 videos; boundaries via measured change points; labels unassigned by design |
| 11 Cross-video analysis | **COMPLETE** | 20 videos, 11 correlations, 16 shared patterns, 16 production rules |
| 12 Master JSON | **COMPLETE** | knowledge-base/ricks_clips_style_bible.json (24.1 MB, 62,491 artifacts) |
| 12b Video reports | **COMPLETE** | 20/20 reports in research/video-reports/ |
| 13 Validation | **COMPLETE** | 447 checks pass; coverage: expected 35,920 extracted 38,912 metrics 38,912 interpretations 38,912 audio 35,922/35,922 |

---

## 11. Known limitations (living list)

- L1: **RESOLVED 2026-12-02** — Google AI Studio free tier `gemini-3.5-flash-lite`
  provides verified image input; see §3.
- L2: View counts are a snapshot and change over time; the snapshot date is recorded.
- L3: YouTube does not expose audience retention; no retention-based claim is possible.
- L4: Camera-vs-object motion separation is unreliable for 2D flat animation with
  uniform translation; uncertainty must be stored rather than guessed.
- L5: The free tier allows 500 requests/day (~16,000 frames/day at 32 frames/request).
  At the 2026-12-04 handover 29,452 frames remained (~1.84 API-days before retries).
  The GitHub workflow and the laptop share this ceiling; only one may run at a time.
- L7: A cloud host cannot recreate the 862 MB of source media on its own; the media must
  be uploaded from this laptop while it is on. The GitHub path solves this with a
  `media-v1` release asset (789 MB) and extracts 720 px JPEGs on the runner; the canonical
  full-resolution PNG archive stays local. The runner refuses a video whose extracted
  frame count differs from the committed manifest. See `cloud/gha/README.md`.
- L6: Two concurrent `run_all` instances once interpreted the same video at the same time,
  producing 624 duplicate records. A single-instance lock now blocks that; health fails on
  duplicate frame ids; the repair is documented in `reports/incident-2026-12-03.md`.

---

## 12. Change log

| Date | Change |
|---|---|
| 2026-11-25 | Project created. Stage 1 measurements recorded. Directory contract fixed. |
| 2026-12-03 | Metrics complete 20/20 (38,912 frames). Interpret running. Added live progress/health dashboard, 15 unit tests, lazy per-batch AI input preparation with cache, ETA anchored after the input pre-pass, and repair of a partial trailing JSONL line on resume. |
| 2026-12-03 | Incident: two overlapping `run_all` runs produced 624 duplicate `VS1Z_Q-Klt8` interpretation records; the free-tier 500 requests/day cap was then exhausted. Deduped with full original + duplicates quarantined, added a single-instance lock, taught the retry parser `18h45m…`/`retryDelay`, added a quota marker and quota-aware ETA, and expanded tests to 19. See `reports/incident-2026-12-03.md`. |
| 2026-12-03 | Added the overnight runner (`overnight.ps1` → `tools/quality-control/overnight.py`): waits for the active run, sleeps locally to the quota reset with zero requests, resumes `run_all -From interpret`, repeats on fresh 429s (max cycles), then continues the offline stages. 34 tests pass; `read_text_auto` now tolerates a log file being appended mid-read. |
| 2026-12-04 | Motion/audio completed overnight (20/20 each, health 106/0/0 after a mid-night power cut). D4 resolved: free tier only. AI batch raised 16 → 32 frames/request with output ceiling 32k and 600 s timeout; revised AI ETA ~2.1–2.5 days, finish ~2026-12-06. |
| 2026-12-04 | Relaunched the overnight runner after the 09:59:58 local reset (the previous runner had died during the night); interpret resumed at 08:32Z. Made the driver POSIX-portable (`run_pipeline.py` venv/interpreter fallback, `build_master.py` portable tool paths) and added `cloud/` (Oracle Always Free runbook, `bootstrap.sh`, `sync.ps1`, `overnight_linux.py`, `verify_frames.py`, `status.sh`, `expected-frames.json`). Added an idempotency guard so `run_all -From interpret` does not overwrite completed audio analyses; 36 tests pass. |
| 2026-12-04 | Cardless handover: Oracle/GCP rejected the prepaid card, so the AI stage moved to GitHub Actions. Created private repo `mi8nd/ricks-research`, uploaded the 20 MP4s as the `media-v1` release (789 MB), added `.github/workflows/interpret.yml` + `cloud/gha/run_interpret.py`. The runner extracts one video at 720 px JPEG, reuses the canonical manifest via a `.jpg` fallback, copies the JPEG without re-encoding, and commits interpretations each run. Added a 310-minute internal deadline (`--max-runtime-minutes`, exit 6) under GitHub's 6-hour cap, a `GOOGLE_API_KEY` env path, and `tests/test_gha_jpeg.py`. 46 tests pass. Local runner stopped at 09:40Z; 9,460/38,912 interpreted. |
| 2026-12-04 | Repo made public at the user's request (unmetered runners). First run failed on missing ffmpeg; installed it explicitly and added a driver guard. A 22-minute 503 spike then aborted the run after 12 errors; replaced the count breaker with a 45-minute no-success window and added per-video commit+push so a killed job loses at most one video. 51 tests pass. |
| 2026-12-05 | Scheduler incident: the 08:10Z run never fired and the 2026-12-04 14:30Z run fired 7.5 h late (after that day's quota was spent), leaving today's 500 requests unused until 13:37Z. Dispatched a run by hand; added five daily schedule slots (08:10–20:10 UTC) and made a daily-quota stop exit green (interpreter returns 3, driver maps 3/6 to 0). A direct API probe confirmed the limit (500/day, `GenerateRequestsPerDayPerProjectPerModel-FreeTier`, reset ~08:00Z). Found ~110 wasted requests from the all-or-nothing parser: it now keeps valid records and re-requests only missing ids. Progress 26,535/38,912 (68.2%), 13/20 videos complete. 57 tests pass. See `reports/status-2026-12-05.md`. |
| 2026-12-06 | **Full pipeline complete.** AI interpretation finished (38,912/38,912 frames, all 20 videos) via GitHub Actions. Storytelling (stage 10): 20/20 videos with measured change-point boundaries, labels intentionally unassigned. Cross-video (stage 11): 20 videos, 11 Spearman correlations, 16 shared patterns, 16 evidence-gated production rules (unsupported categories: character_proportions, materials, narration recorded as explicit gaps). Motion summary rebuild fixed (analyze_motion.py now reads complete pairs.jsonl). Video report builder added (stage 12b). Master JSON built (24.1 MB, 62,491 artifacts hashed). All 447 validation checks pass. Test suite: 75 tests pass. Research corpus complete and verified; ready for Final Approval Gate. |

---

## 13. Open decisions awaiting the user

- **D1 - Source media.** RESOLVED 2026-12-02 — 20 verified files in
  `research/original-media/` (`RVnC1DSfK30` replaced by `WbRdDyaPuAU`).
- **D2 - Storage location.** RESOLVED — `D:\web-design\YT_PROJECT` (~171 GB free at the
  time of the AI stage start).
- **D3 - Vision provider.** RESOLVED 2026-12-02 — Google AI Studio free tier
  `gemini-3.5-flash-lite`, direct REST.
- **D4 - Quota strategy (RESOLVED 2026-12-04).** User decision: **$0 spend** — no paid
  tier, no multi-key/multi-project evasion. Free tier only, resuming daily via
  `overnight.ps1`. Official-docs facts recorded: limits are per project (not per key);
  RPD resets midnight Pacific (= the measured 09:59:58 local); the $300 GCP trial credit
  explicitly cannot pay for Gemini API usage, so the trial path was rejected. Batch size
  raised 16 → 32 with `max_output_tokens` 8192 → 32768 and timeout 300 → 600 s: worst case
  (heavy parse failures, self-correcting splits) ≈ the old 4.2-day pace, expected ≈ 2.1–2.5
  days. Batch 64 was rejected: 33,380 frames need 522 requests > 500/day, so one day is
  arithmetically impossible, and 33k-token requests gamble the free-tier TPM limit.
- **D5 - Execution host while away (RESOLVED 2026-12-04: GitHub Actions).** Oracle and GCP
  both rejected the available prepaid/virtual card, so the cardless path is a private
  GitHub repo (`mi8nd/ricks-research`) plus a GitHub-hosted `ubuntu-latest` runner. The
  20 MP4s are a `media-v1` release asset (789 MB, not git); the runner extracts one video
  at a time at 720 px JPEG, interprets the missing frames, deletes the frames, and commits
  the interpretations. Schedule 08:10/14:30 UTC; 6 h/job, 2,000 min/month private-repo
  limit. The Oracle bundle remains as a fallback but needs a card Oracle accepts. The
  laptop runner was stopped at 2026-12-04T09:40Z to avoid sharing the 500/day quota.
