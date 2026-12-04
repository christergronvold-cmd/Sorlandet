"""Positions heard but never published come back into the track, once.

4 December 2026: two hours of her leaving Las Palmas were heard, committed and never
pushed. data/recovered.json holds what the run's log still had; the job merges it.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
os.environ.setdefault("AISSTREAM_API_KEY", "fake")
import update as U                                                   # noqa: E402

fails = []
tmp = Path(tempfile.mkdtemp()) / "recovered.json"
tmp.write_text(json.dumps({"points": [
    {"t": "2026-12-04T13:00:00Z", "lat": 28.12, "lon": -15.41, "sog": None, "cog": None},
    {"t": "2026-12-04T12:00:00Z", "lat": 28.14, "lon": -15.42, "sog": None, "cog": None},
]}), encoding="utf-8")
U.RECOVERED = tmp
track = [{"t": "2026-12-04T12:00:00Z", "lat": 28.14, "lon": -15.42, "sog": 0.0, "cog": 0},
         {"t": "2026-12-04T15:00:00Z", "lat": 28.21, "lon": -15.41, "sog": 6.0, "cog": 278}]
once = U.merge_recovered(track)
if [p["t"][11:16] for p in once] != ["12:00", "13:00", "15:00"]:
    fails.append(f"recovered point not merged in time order: {[p['t'] for p in once]}")
if once[0]["sog"] != 0.0:
    fails.append("a point already in the track was overwritten by the recovered copy")
if len(U.merge_recovered(once)) != 3:
    fails.append("merging twice added the same point twice")
U.RECOVERED = tmp.with_name("missing.json")
if U.merge_recovered(track) != track:
    fails.append("with no recovered file the track should come back untouched")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
