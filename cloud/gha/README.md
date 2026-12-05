# GitHub Actions continuation (cardless)

The laptop cannot stay on, and Oracle/GCP both reject the available prepaid
card. GitHub Actions is the only cardless host that can run the AI stage. This
directory holds the runner-side driver and the workflow that uses it.

## How it works

```
GitHub release `media-v1`  ──►  ubuntu-latest job
  (20 source MP4s, 789 MB)         │
                                   ├─ download media
                                   ├─ extract one video at a time
                                   │   720 px JPEG (~0.13 MB/frame)
                                   ├─ run the unchanged interpreter
                                   │   (resumes by frame id)
                                   ├─ delete frames
                                   └─ commit interpretations to `main`
```

- **Inputs that live in git:** `research/extracted-frames/<id>/frames.manifest.jsonl`,
  `canonical-timeline.jsonl`, and the interpretations written so far.
- **Inputs that live in the release:** the 20 MP4s. They are not in git.
- **Output:** `research/frame-interpretations/<id>.interpretations.jsonl`,
  committed after every run.
- **Frames:** extracted at 720 px, the width the interpreter already sends, as
  JPEG. The canonical manifest names a PNG; `resolve_frame_path` falls back to
  the same stem with `.jpg`, and `prepare_input` copies it without re-encoding.
  Each record's `image_sent` says so (`encoder: ffmpeg mjpeg -q:v 2`,
  `quality: null`), so no claim is made that the model saw a PNG.
- **Durability:** the driver commits and pushes after every video, so a cancelled
  job or a dead runner loses at most one video's interpretations. The workflow's
  final commit step is a second backstop.
- **Disk:** one video at a time, deleted afterwards. The 4K `LUGcyIwlcto`
  (6,024 frames) peaks around 1 GB, far under the runner's ~14 GB.
- **Time:** a job stops scheduling new batches after 310 minutes, leaving
  40 minutes under GitHub's 6-hour cap to flush and commit.

## Quota rules

- The Gemini free tier is **500 requests per project per Pacific day**, shared
  by every machine. Never run the laptop pipeline and the workflow at the same
  time; they will 429 each other.
- A daily 429 writes `QUOTA_EXHAUSTED.json` and the interpreter exits 3. The file
  is git-ignored on purpose, so the next scheduled run starts a fresh window.
  The driver treats that as a planned stop (exit 0, green), not a failure.
- Five schedules: `08:10, 11:10, 14:10, 17:10, 20:10 UTC`. GitHub's scheduler
  sometimes delays or drops a run (on 2026-12-05 the 08:10 run never fired and
  the 14:30 one fired 7.5 h late), so extra slots are cheap insurance. A run
  that finds the quota already spent exits in a few minutes.

## Is there work left? (read this from a phone)

Open `reports/cloud-status.json` in the repo:

```
done / total / percent / remaining_frames / complete
```

Tap **Run workflow** only when **all three** are true:

1. `"complete": false`
2. no run is yellow (in progress)
3. `updated_at_utc` is more than ~3 hours old

One tap is enough — a second tap just queues a duplicate behind the concurrency
group. If `"complete": true`, the AI stage is done; go to the laptop and run
`run_all.ps1 -From story`.

## Monitor from a phone

```bash
gh run list  --repo mi8nd/ricks-research --limit 5
gh run watch --repo mi8nd/ricks-research
gh run view  --repo mi8nd/ricks-research --log | tail -n 40
```

Or open `https://github.com/mi8nd/ricks-research/actions`.

The workflow log prints, per video: frames left, extraction seconds, and the
interpreter's `frames/min` / ETA lines.

## Start a run by hand

```bash
gh workflow run interpret.yml --repo mi8nd/ricks-research
```

Do this only when the laptop pipeline is stopped. The first run today uses
whatever is left of the current quota window.

## After the AI stage finishes

The workflow stops doing useful work when every manifest is fully interpreted.
Then, on the laptop:

```powershell
.\run_all.ps1 -From story      # story → cross → master → validate
.\progress.ps1 -Health
```

Those stages need the local archive (frames, metrics, audio, motion), which was
never uploaded. The workflow's interpretations are already in the repo; pull
them before running:

```powershell
git pull
```

## Limits and failure modes

| Limit | Effect | Mitigation |
|---|---|---|
| 6 h per job | job killed | internal 310-minute deadline |
| 500 requests/day | 429, interpreter exits 3 | driver exits green; next scheduled window resumes |
| GitHub scheduler delay | a run starts hours late or not at all | five daily slots (08:10–20:10 UTC) |
| ~14 GB disk | extraction fails | JPEG at 720 px, one video at a time |
| 503 "model busy" | retried with capped backoff; run aborts only after 45 min with no success | per-video commits keep everything written; next run resumes |
| frame-count mismatch | driver aborts that video | refuses to interpret misaligned frames |

The repo is **public**, so standard runners are unmetered and the former
2,000-minute private-repo ceiling does not apply. Flip it back to private once
the AI stage is done if the style bible should not stay public; the offline
stages do not need cloud minutes.

## Files

| File | Role |
|---|---|
| `.github/workflows/interpret.yml` | schedule/dispatch, media download, run, commit |
| `cloud/gha/run_interpret.py` | per-video extract → interpret → delete loop |
| `cloud/gha/write_status.py` | writes `reports/cloud-status.json` after every run |
| `cloud/gha/original-media.tar` | local-only tarball uploaded to the `media-v1` release |
| `cloud/gha/README.md` | this file |
