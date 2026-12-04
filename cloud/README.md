# Cloud continuation

Two paths exist. **GitHub Actions is the primary one now** (cardless, no VM, no
card): see `cloud/gha/README.md`. The Oracle Always Free VM described below is
the fallback for when a card Oracle accepts is available.

This folder's Oracle bundle lets the research finish on a **free** Linux VM while
the laptop is off. It is the POSIX counterpart of `overnight.ps1` / `run_all.ps1`.

Nothing here changes the research rules: no sampling, no demos, no paid services,
no invented measurements. The VM resumes the same per-frame interpretation and then
runs the offline stages (story → cross → master → validate).

---

## Read this first: the one hard dependency

The AI stage needs the **original PNG frames**, and those are derived from the
**862 MB of original media** in `research/original-media/`. That media lives only on
this laptop.

* If the laptop will be **off and away**, the media must be uploaded to the VM
  **while the laptop is still on** (`cloud/sync.ps1`).
* There is no way for the VM to invent those files. Re-downloading the 20 Shorts with
  `yt-dlp` on the VM is possible but **not byte-identical** and can change frame counts,
  which would break the frame-id contract. It is a last resort, not the default.
* If the laptop will stay on, you do not need a VM at all: the local
  `overnight.ps1` runner already does the same work.

**Decision:** if you cannot upload before the laptop leaves, leave the laptop plugged
in and on with the overnight runner instead. The quota is ~50 minutes of API time per
day, so the laptop only needs to be awake for that.

---

## What is free (and what is not)

| Option | Cost | RAM | Notes |
| --- | --- | --- | --- |
| Oracle Cloud **Always Free** Ampere A1 | $0 forever | up to 4 OCPU / 24 GB (console may offer 2/12) | arm64, 200 GB block storage. Best fit. |
| GCP $300 trial | $0 for ~90 days | e2-standard-2 (8 GB) | **Prepaid/virtual cards are rejected**; the trial credit also cannot pay for Gemini API, only Compute Engine. |
| GitHub Actions | $0 | 7 GB | 14 GB disk cannot hold the 49.5 GB of frames; 6 h job limit; not persistent. |

Oracle is the realistic free host. Oracle accepts debit cards **with a major credit-card
logo that do not require a PIN**; virtual/temporary cards are often rejected, and free
ARM capacity is frequently exhausted in popular regions. Try several availability
domains if the first fails.

---

## Step 1 — Create the Oracle account (phone is fine)

1. Go to <https://signup.oraclecloud.com>.
2. Use a real email you can open on the phone (verification link is valid 30 minutes).
3. Pick a **home region** near you; note it — free resources are only free in the home region.
4. Add the card. If it is rejected, try another region or another card; do not retry a
   hundred times (it can lock the signup).
5. Wait for the "account ready" email (usually minutes, sometimes hours).

## Step 2 — Create the VM

In the Oracle console: **Compute → Instances → Create instance**.

* **Image:** Ubuntu 24.04 (or 22.04), **aarch64**.
* **Shape:** `VM.Standard.A1.Flex` (Ampere). Set **2 OCPU / 12 GB** (or up to 4/24).
* **Boot volume:** **200 GB** (Always Free includes 200 GB total). The default ~47 GB is
  too small for the 49.5 GB of PNGs.
* **SSH key:** upload your public key (`~/.ssh/oracle_rsa.pub`) or let Oracle generate one
  and download the private key. You will need it for `scp`/`ssh`.
* Networking: keep the default public IP and the default security list (SSH/22 open).

Wait until the instance is **Running**, then copy its **public IP**.

## Step 3 — Upload from this laptop (must be done while it is on)

From `D:\web-design\YT_PROJECT\research-project` in PowerShell:

```powershell
.\cloud\stop-local.ps1          # stop the laptop run cleanly first
.\cloud\sync.ps1 -Vm ubuntu@<PUBLIC_IP> -Key "$HOME\.ssh\oracle_rsa" -UploadKey
```

The SSH key pair used here is `C:\Users\<you>\.ssh\oracle_rsa` (generate with
`ssh-keygen -t ed25519 -f "$HOME\.ssh\oracle_rsa" -N '""'`; paste `oracle_rsa.pub`
into Oracle when creating the instance).

* `-UploadKey` copies `~/.local/share/opencode/auth.json` to the VM with mode 600.
  Omit it and set `GOOGLE_API_KEY` during bootstrap instead.
* The upload is about **1.3 GB** (862 MB media + 281 MB metrics + 60 MB motion +
  46 MB metadata + audio features + AI progress). At <10 Mbps expect ~25–40 minutes.
* If it is interrupted, re-run with `-SkipMedia` after the media finished.
* It deliberately skips `extracted-frames` (49.5 GB), `contact-sheets` (856 MB) and
  `ai-input-cache` (822 MB); the VM regenerates frames from the media.

## Step 4 — Prepare the VM

```bash
ssh -i ~/.ssh/oracle_rsa ubuntu@<PUBLIC_IP>
cd ~/ricks
GOOGLE_API_KEY='<the key>' bash cloud/bootstrap.sh     # omit the env var if you used -UploadKey
```

Bootstrap installs `python3-venv`, `ffmpeg`, `rsync`, and the Python deps
(`pillow`, `jsonschema`, `opencv-python-headless`). It does **not** install librosa:
the audio features were computed on the laptop and uploaded, so they are not recomputed.

## Step 5 — Extract and verify frames, then start

```bash
cd ~/ricks
nohup python3 cloud/overnight_linux.py --prepare >> logs/overnight.log 2>&1 &
```

`--prepare` does three things in order:

1. runs `tools/run_pipeline.py --stage frames` (re-extracts ~49.5 GB of PNGs; ~1 hour on 2 OCPU);
2. runs `cloud/verify_frames.py`, which compares each new `extraction-report.json` to
   `cloud/expected-frames.json` (source SHA-256, source frame count, canonical positions).
   **If anything differs it stops and refuses to interpret** — no silent drift;
3. resumes interpretation and keeps going across daily quota resets, then runs
   story → cross → master → validate.

To do it by hand instead:

```bash
python3 tools/run_pipeline.py --stage frames
python3 cloud/verify_frames.py          # must print OK
nohup python3 cloud/overnight_linux.py >> logs/overnight.log 2>&1 &
```

## Step 6 — Monitor from the phone

SSH app (Termius, JuiceSSH, Blink) → connect with the same key → then:

```bash
cd ~/ricks
bash cloud/status.sh
tail -n 20 logs/overnight.log
```

`status.sh` prints: current UTC time, quota marker (and reset time), interpretations
per video and total, pipeline state, disk use, last log lines, and whether the runner
is alive. No network calls, no writes.

## Step 7 — Stop or retrieve

* Stop cleanly: `touch ~/ricks/logs/overnight.stop` (the runner exits at the next safe point).
* Results to keep: `knowledge-base/`, `research/frame-interpretations/`,
  `research/storytelling/`, `research/cross-video-analysis/`, `reports/`, `logs/`.
  Pull them back with `scp -r ubuntu@<IP>:~/ricks/knowledge-base .` etc.
* When finished you can terminate the instance; the Always Free account stays free.

---

## Daily quota reality

The Google AI Studio free tier allows **500 requests/day per project** (batch 32 →
16,000 frames/day) and resets at **midnight Pacific**. The whole job needs ~33,380
more frames, i.e. **about 2.1 API-days**. The VM is idle (zero network) between resets;
`overnight_linux.py` sleeps locally and wakes 60 s after the recorded reset.

Do **not** run the laptop and the VM at the same time: they share the same project
quota and will 429 each other. Stop one before starting the other.

---

## Files

| File | Purpose |
| --- | --- |
| `bootstrap.sh` | Install venv, ffmpeg, Python deps; optionally write the API key. |
| `sync.ps1` | Upload the minimum file set from Windows to the VM. |
| `stop-local.ps1` | Stop the laptop pipeline cleanly before the handover. |
| `overnight_linux.py` | Wait for quota, resume interpret, then run downstream stages. |
| `verify_frames.py` | Prove the VM decoded every video identically to the laptop. |
| `expected-frames.json` | Fingerprint of the original extraction (SHA-256 + counts). |
| `status.sh` | Read-only progress report for SSH/phone. |

## Security

* The API key is never written into this repository. `sync.ps1 -UploadKey` copies it
  straight to `~/.local/share/opencode/auth.json` on the VM with mode 600.
* Keep the SSH private key on your devices only. Oracle's default security list only
  opens port 22; do not open more.
* The key is a free-tier key. If it is ever exposed, revoke it in AI Studio and re-issue.
