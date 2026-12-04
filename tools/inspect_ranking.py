import json
from pathlib import Path

d = json.loads(Path("research/selected-videos/top20-ranking.json").read_text(encoding="utf-8"))
rank = d["ranking"]
total = sum(e["duration_seconds"] for e in rank)
print(f"selected={d['selected_count']} total_duration_s={total:.1f} ({total/60:.1f} min)")
print(f"canonical frames at 30fps: {int(total*30)+len(rank)}")
print()
hdr = f"{'#':>2} {'views':>12} {'dur_s':>6} {'fps':>6} {'res':>9}  {'id':11}  title"
print(hdr)
for e in rank:
    print(f"{e['rank']:>2} {e['view_count']:>12,} {e['duration_seconds']:>6.1f} "
          f"{str(e.get('original_fps')):>6} {str(e.get('source_resolution')):>9}  "
          f"{e['video_id']:11}  {(e['title'] or '')[:50]}")

print()
fps_counts = {}
res_counts = {}
for e in rank:
    fps_counts[str(e.get("original_fps"))] = fps_counts.get(str(e.get("original_fps")), 0) + 1
    res_counts[str(e.get("source_resolution"))] = res_counts.get(str(e.get("source_resolution")), 0) + 1
print("fps distribution:", fps_counts)
print("resolution distribution:", res_counts)
print("min/max duration:", min(e["duration_seconds"] for e in rank), max(e["duration_seconds"] for e in rank))
print("view range:", f"{min(e['view_count'] for e in rank):,}", "to", f"{max(e['view_count'] for e in rank):,}")
