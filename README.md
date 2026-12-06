# RICKS CLIPS — Exhaustive Video Research System

A reproducible research pipeline that studies the 20 highest-viewed YouTube Shorts of
[`@RicksClips3000`](https://www.youtube.com/@RicksClips3000) at three linked
granularities: every original source frame, every canonical 30 FPS timeline position, and
every corresponding ~33.333 ms audio interval.

**This repository is research only.** `DEMO_AUTHORIZED = false`. No animation demo, no
production scene, and no animation engine exists here, and none may be created without
explicit user approval after the research is delivered.

`PROJECT_MAP.md` is the source of truth. Read it first; if it disagrees with the code,
the code is wrong.

---

## Current state

| Stage | State |
|---|---|
| 1 Workspace, hardware, storage, models | **complete** (measured, see PROJECT_MAP §2–3) |
| 2 Architecture documents | **complete** |
| 3 Channel inventory and ranking | **complete** (155 Shorts; 20 selected) |
| 4 Media inspection + frame/audio extraction | **complete** (20/20; 38,912 source frames) |
| 5 Contact sheets | **complete** (35,920 canonical positions) |
| 6 Computer-vision metrics | **complete** (38,912 frames) |
| 7 AI frame interpretation | **complete** (38,912/38,912 frames, all 20 videos) |
| 8 Audio analysis | **complete** (20/20) |
| 9 Motion analysis | **complete** (20/20) |
| 10 Storytelling segmentation | **complete** (20/20; labels unassigned by design) |
| 11 Cross-video analysis | **complete** (20 videos, 11 correlations, 16 patterns, 16 rules) |
| 12 Master JSON + reports | **complete** (24.1 MB, 62,491 artifacts) |
| 13 Validation | **pass** (447 checks) |
| 14 Report and delivery | **ready for Final Approval Gate** |

`DEMO_AUTHORIZED=false` · `ANIMATION_PRODUCTION_UNLOCKED=false` · `RESEARCH_COMPLETE=true`

`DEMO_AUTHORIZED=false` · `ANIMATION_PRODUCTION_UNLOCKED=false` · `RESEARCH_COMPLETE=false`

---

## Requirements

Already installed and verified on this machine:

- Python 3.14.5 with a project venv at `.venv`
  (numpy 2.5.5, opencv-python-headless 5.1.0, scipy 1.18.1, librosa 1.0.1,
  soundfile 0.14.0, Pillow 13.0.0, jsonschema 4.26.0)
- FFmpeg / FFprobe 8.0.1
- yt-dlp 2026.08.19
- OpenCode CLI (for the verified vision provider)

## Layout

```
config/      settings, JSON Schema, channel config
research/    all collected data (inventory, media, frames, metrics, audio, ...)
knowledge-base/  master JSON, manifest, validation report
tools/       one directory per pipeline stage
reports/     human-readable reports
logs/        processing logs
.opencode/agents/  seven agent role definitions with separated ownership
```

## Pipeline

Each stage is a standalone script, resumable, and writes only into its own directory.

```powershell
$py = ".\.venv\Scripts\python.exe"

# Stage 3 - inventory and ranking (metadata only, no media)
& $py tools\channel-inventory\inventory.py flat
& $py tools\channel-inventory\inventory.py detail
& $py tools\channel-inventory\inventory.py build

# Stage 4 - requires authorized media in research\original-media\
& $py tools\video-inspection\inspect_media.py
& $py tools\frame-extraction\extract_frames.py
& $py tools\audio-analysis\extract_audio.py

# Stage 5 - contact sheets
& $py tools\contact-sheets\make_sheets.py --video <VIDEO_ID>

# Stage 6 - numeric per-frame metrics
& $py tools\computer-vision\analyze_frames.py --video <VIDEO_ID>

# Stage 7 - AI frame interpretation (verified vision provider)
& $py tools\ai-frame-analysis\vision_capability_test.py      # re-verify capability
& $py tools\ai-frame-analysis\interpret_frames.py --video <VIDEO_ID>

# Stage 8 - audio analysis
& $py tools\audio-analysis\analyze_audio.py --only <VIDEO_ID>

# Stage 9 - motion analysis
& $py tools\motion-analysis\analyze_motion.py --video <VIDEO_ID>

# Stage 10 - storytelling segmentation
& $py tools\storytelling-analysis\segment_story.py --video <VIDEO_ID>

# Stages 11-13 (+ per-video reports)
& $py tools\json-builder\cross_video.py
& $py tools\json-builder\build_master.py
& $py tools\json-builder\build_video_reports.py
& $py tools\quality-control\validate.py
```

## One command (all stages)

For repeated runs, use the wrapper instead of typing each stage:

```powershell
powershell -ExecutionPolicy Bypass -File .\run_all.ps1
```

It runs inspect → frames → audio_extract → sheets → metrics → interpret →
audio_analyze → motion → story → cross → master → reports → validate, one video at a time,
and stops on the first real error. Every stage is resumable, so re-running the same
command continues where it stopped. Full transcript: `logs\run_all.log`.

Options:

```powershell
.\run_all.ps1 -SkipAI          # everything except AI interpretation
.\run_all.ps1 -From metrics    # resume at a specific stage
.\run_all.ps1 -From audio_analyze -Until motion   # run a stage range only
```

Stage output is streamed live now. You will see per-video frame/pair/batch lines in the
same window, and they are also appended to `logs\run_all.log` and the per-stage logs.

Only one pipeline run may write at a time. A second `run_all.ps1`/`run_pipeline.py`
exits with code 4 and points at `logs\run.lock`; a stale lock from a dead process is
replaced automatically.

The Google free tier allows **500 generateContent requests per day** for
`gemini-3.5-flash-lite` (about 8,000 frames at 16 frames/request). When that cap is hit,
the AI stage writes `research\frame-interpretations\QUOTA_EXHAUSTED.json` and stops
immediately instead of retrying. Re-run the same command after the recorded
`retry_after_utc`; completed frames are skipped. The progress ETA accounts for the daily
cap while the marker is active.

### While the AI stage is paused

Stages 8 (audio analysis) and 9 (motion analysis) do not call the provider and can run
during a quota pause:

```powershell
.\run_all.ps1 -From audio_analyze -Until motion
```

Storytelling (stage 10) reads the AI interpretations, so it should wait until the
interpretation stage is complete.

### Overnight runner

```powershell
.\overnight.ps1                 # wait for the current run, resume AI at the quota reset
.\overnight.ps1 --dry-run       # print the plan, launch nothing
.\overnight.ps1 --max-cycles 8  # quota cycles (days) before giving up
```

What it does, in order:

1. waits for any active pipeline run to finish (local file polling, no network);
2. while `QUOTA_EXHAUSTED.json` is active it **sleeps locally until the recorded reset
   time - zero requests**;
3. launches `run_all.ps1 -From interpret`, which skips completed frames and runs the AI
   stage, then the offline stages (story, cross, master, validate);
4. a fresh 429 writes a new marker and the cycle repeats (up to `--max-cycles` days).

Stop cleanly at any time: `New-Item logs\overnight.stop -ItemType File`.
Transcript: `logs\overnight.log`. It asks Windows not to sleep while it works; keep the
laptop plugged in anyway.

### Cloud continuation (GitHub Actions)

Oracle and GCP both reject the available prepaid card, so the AI stage runs on a
cardless GitHub-hosted runner. The laptop pipeline is stopped; the runner does the
network work and commits interpretations back to `main`.

- Repo: `https://github.com/mi8nd/ricks-research` (private)
- Workflow: `.github/workflows/interpret.yml` — scheduled 08:10 and 14:30 UTC
- Media: release `media-v1` (789 MB of MP4s; not in git)
- Driver: `cloud/gha/run_interpret.py` — extracts one video at 720 px JPEG,
  interprets the missing frames, deletes the frames
- Runbook: `cloud/gha/README.md`

Monitor from a phone:

```bash
gh run list  --repo mi8nd/ricks-research --limit 5
gh run watch --repo mi8nd/ricks-research
```

Manual start (only while the laptop pipeline is stopped):

```bash
gh workflow run interpret.yml --repo mi8nd/ricks-research
```

The workflow and the laptop share the same 500-requests/day project quota; never run
both. The older Oracle Always Free VM bundle is still in `cloud/` as a fallback, but
it requires a card Oracle accepts and an 862 MB upload while the laptop is on.

## Progress dashboard

Run this at any time, in a second PowerShell window, to see exact counts instead of
guessing from the coarse `status` command:

```powershell
.\progress.ps1                 # full table: per stage, per video, ETA, health
.\progress.ps1 -Health         # structural health check only
.\progress.ps1 -Json           # machine-readable report
.\progress.ps1 -Watch          # refresh every 30 seconds
.\progress.ps1 -Watch -Interval 60
```

Each run writes:

- `reports\progress.md` — readable dashboard with per-video metrics/AI/audio/motion counts
- `reports\progress.json` — the same data for tools and agents
- `reports\health-report.json` — only with `-Health`

The dashboard distinguishes:

- **metrics complete** (all source frames have numeric records),
- **AI complete** (all source frames interpreted),
- **fully complete** (all stages, including audio/motion/story, done),
- **structural failures** (malformed JSONL, duplicate IDs, checkpoint overruns) from
  **expected missing work** (a stage that has not run yet).

It is read-only; it never edits research data. A partial last JSONL line is reported as a
writer-in-progress warning, not corruption.

## Tests

```powershell
.\run_tests.ps1
# or
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The tests cover progress counts, health checks, malformed/partial JSONL handling, stale
runner state, atomic state writes, the live streaming/timeout runner, the single-instance
lock, duplicate-record health checks, and safe deduplication.

## Duplicate-record repair

```powershell
.\.venv\Scripts\python.exe tools\quality-control\dedupe_interpretations.py
.\.venv\Scripts\python.exe tools\quality-control\dedupe_interpretations.py --video VS1Z_Q-Klt8 --apply
```

Dry run by default. With `--apply`, it keeps the first record per `frame_id`, copies the
complete original file and every later duplicate into
`research\frame-interpretations\_duplicates\`, then atomically rewrites the canonical
file. Nothing is deleted.

## Resource policy (this machine)

2 physical cores, 7.88 GiB RAM, Intel HD 520, no CUDA.

- one FFmpeg decode at a time;
- `cv2.setNumThreads(1)`, `OMP_NUM_THREADS=1`;
- frames streamed, never loaded as arrays;
- append-only JSONL with checkpoints every ~200–300 frames;
- AI inputs are downscaled lazily per batch and cached in `research\ai-input-cache\`, so
  the first provider call starts immediately instead of after a full-video pre-pass;
- an unterminated JSONL line left by a hard stop is repaired before the next append;
- every stage resumable from its checkpoint.

## Honesty rules enforced in code

- Measurements carry `method`, `units`, and `confidence`; estimates are labelled estimates.
- Luminance is display-referred, never described as photometric.
- AI interpretations are tagged `source: "ai_interpretation"` and name their model.
- Camera-vs-object motion is reported `indeterminate` when flat 2D art makes it
  physically ambiguous.
- Missing data is written as `{"status":"unavailable","reason":...}`. Nothing is silently
  skipped.
- No production rule may be emitted without a resolvable video + timestamp + frame
  reference; the validator fails the build if one is missing.
- An unfinished run validates as `incomplete`, never `pass`.

## Known limitations

See `PROJECT_MAP.md` §11 and `knowledge-base/validation-report.json`
`unresolved_uncertainties`.
