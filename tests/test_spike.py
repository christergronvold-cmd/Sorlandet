"""A lone garbled fix at the quay must not become a needle on the map.

25 November 2026, 02:49 UTC: moored in Las Palmas, NAVSTAT 5, nought knots - and one
report put her 2.6 nm due north before the next had her back alongside. The map drew a
line straight out of the harbour and back for nine days.

The filter must drop that one, and must keep a real out-and-back: on 2 November she came
up the Guadalquivir at four knots, anchored five miles on, and later went back.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
os.environ.setdefault("AISSTREAM_API_KEY", "fake")
import update as U                                                   # noqa: E402

fails = []

las_palmas = [
    {"t": "2026-11-25T02:16:50Z", "lat": 28.14597, "lon": -15.42765, "sog": None, "cog": None},
    {"t": "2026-11-25T02:49:53Z", "lat": 28.18902, "lon": -15.42766, "sog": 0.0, "cog": 256},
    {"t": "2026-11-25T03:31:54Z", "lat": 28.14598, "lon": -15.42766, "sog": 0.0, "cog": 256},
]
got = [p["t"] for p in U.drop_spikes(las_palmas)]
if "2026-11-25T02:49:53Z" in got:
    fails.append("the stray fix 2.6 nm north of the Las Palmas quay is still in the track")
if len(got) != 2:
    fails.append(f"the fixes either side of the stray one should both stay, got {got}")

guadalquivir = [
    {"t": "2026-11-02T17:38:17Z", "lat": 36.79713, "lon": -6.81475, "sog": 4.4, "cog": 57},
    {"t": "2026-11-02T19:54:09Z", "lat": 36.84189, "lon": -6.72346, "sog": 0.1, "cog": 21},
    {"t": "2026-11-03T01:51:38Z", "lat": 36.80034, "lon": -6.81521, "sog": 0.1, "cog": 277},
]
if len(U.drop_spikes(guadalquivir)) != 3:
    fails.append("a real passage out to an anchorage and back was cut from the track -"
                 " she reported four knots on the way, so it was no glitch")

track = (Path(__file__).resolve().parent.parent / "data" / "track.json")
import json                                                          # noqa: E402
pts = json.loads(track.read_text(encoding="utf-8"))["points"]
if len(U.drop_spikes(pts)) != len(pts):
    fails.append("data/track.json still holds a stray fix the filter would drop")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
