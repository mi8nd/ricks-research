#!/usr/bin/env bash
# Quick status for phone/SSH monitoring. Read-only.
#   bash cloud/status.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

echo "== now (UTC) =="
date -u +"%Y-%m-%dT%H:%M:%SZ"

echo
echo "== quota marker =="
if [ -f research/frame-interpretations/QUOTA_EXHAUSTED.json ]; then
  python3 - <<'PY'
import json
m = json.load(open("research/frame-interpretations/QUOTA_EXHAUSTED.json"))
print("paused at", m.get("at_utc"), "resumes", m.get("retry_after_utc"))
PY
else
  echo "none (not paused)"
fi

echo
echo "== interpretations per video =="
total=0
for f in research/frame-interpretations/*.interpretations.jsonl; do
  [ -e "$f" ] || continue
  n=$(wc -l < "$f")
  total=$((total + n))
  printf "  %-24s %6d\n" "$(basename "$f" .interpretations.jsonl)" "$n"
done
echo "  TOTAL: $total"

echo
echo "== pipeline state =="
if [ -f logs/pipeline-state.json ]; then
  python3 - <<'PY'
import json
s = json.load(open("logs/pipeline-state.json"))
print("status=%s stage=%s video=%s index=%s/%s updated=%s" % (
    s.get("status"), s.get("stage"), s.get("video_id"),
    s.get("video_index"), s.get("video_total"), s.get("updated_at_utc")))
PY
else
  echo "no state yet"
fi

echo
echo "== disk =="
df -h . | awk 'NR==1 || NR==2'

echo
echo "== last overnight log lines =="
tail -n 8 logs/overnight.log 2>/dev/null || echo "no overnight.log yet"

echo
echo "== process =="
pgrep -af "overnight_linux|run_pipeline|interpret_frames" || echo "nothing running"
