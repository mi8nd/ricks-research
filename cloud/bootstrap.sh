#!/usr/bin/env bash
# One-time setup on a fresh Ubuntu VM (Oracle Always Free Ampere A1, arm64, 22.04/24.04).
#
#   cd ~/ricks
#   GOOGLE_API_KEY='...' bash cloud/bootstrap.sh
#
# The key is optional: if omitted, create ~/.local/share/opencode/auth.json yourself
# with {"google":{"key":"..."}} (mode 600). Never commit the key to the repository.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "== project root: $ROOT"
echo "== installing system packages (ffmpeg is required for frame extraction)"
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip ffmpeg rsync ca-certificates

echo "== creating venv"
python3 -m venv .venv
# shellcheck disable=SC1091
. .venv/bin/activate
python3 -m pip install --upgrade pip wheel

echo "== installing Python dependencies"
# interpret_frames.py uses cv2 (downscale + JPEG); validate.py uses jsonschema.
# Pillow is used by the contact-sheet tool if it is ever run here.
python3 -m pip install --no-cache-dir pillow jsonschema opencv-python-headless

if [ -n "${GOOGLE_API_KEY:-}" ]; then
  echo "== writing Google API key to ~/.local/share/opencode/auth.json"
  mkdir -p "$HOME/.local/share/opencode"
  python3 - "$GOOGLE_API_KEY" <<'PY'
import json, os, sys
path = os.path.expanduser("~/.local/share/opencode/auth.json")
with open(path, "w", encoding="utf-8") as fh:
    json.dump({"google": {"key": sys.argv[1]}}, fh)
os.chmod(path, 0o600)
print("wrote", path)
PY
fi

echo "== verifying"
python3 - <<'PY'
import sys
print("python", sys.version.split()[0])
import cv2, PIL, jsonschema  # noqa: F401
print("opencv", cv2.__version__)
print("pillow", PIL.__version__)
print("jsonschema", jsonschema.__version__)
PY
ffmpeg -version | head -n 1

echo
echo "Bootstrap complete. Next:"
echo "  1) bash cloud/verify_frames.py            # after frames are extracted (see README)"
echo "  2) python3 cloud/overnight_linux.py --dry-run"
echo "  3) nohup python3 cloud/overnight_linux.py >> logs/overnight.log 2>&1 &"
