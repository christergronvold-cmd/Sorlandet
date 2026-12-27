"""The run in to Fernando de Noronha goes round the island, not over it.

27 December 2026: the expected course arrived south-east of the island and was drawn
straight across it to the anchorage on the north side. Two causes: "arrived" meant within
twelve miles of the goal in any direction, and the run in skipped the sea entrance it had
been aimed at. Off the network: a box stands in for the island in the land mask.
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import sailrouter as SR  # noqa: E402
import update as U  # noqa: E402

fails = []
port = next(q for q in json.loads((ROOT / "data" / "ports.json").read_text())["ports"]
            if q["name"] == "Fernando de Noronha")
goal = (port["lat"], port["lon"])
ISLAND = (-3.95, -3.75, -32.47, -32.37)          # the land mask's footprint of the island


def is_sea(la, lo):
    return not (ISLAND[0] <= la <= ISLAND[1] and ISLAND[2] <= lo <= ISLAND[3])


class Wind:
    def __init__(self, frm):
        self.frm = frm

    def at(self, la, lo, when):
        return 7.0, self.frm


for start, frm in [((-3.0, -31.2), 110), ((-3.9, -31.6), 90), ((-3.3, -31.9), 120)]:
    ap = U.approach_waypoints(port, start)
    r = SR.isochrone_route(start, ap[0] if ap else goal, datetime.now(timezone.utc), Wind(frm),
                           is_sea=is_sea, step_h=3,
                           approach=(ap + [goal]) if ap else None)
    pts = [(p["lat"], p["lon"]) for p in r["points"]]
    # Every leg but the last is open water; the last is the harbour itself, inside the mask.
    for a, b in zip(pts[:-2], pts[1:-1]):
        if not SR.leg_clear(a, b, is_sea):
            fails.append(f"from {start}: the leg {a} -> {b} crosses the island")
    if pts[-2][0] < ISLAND[1]:
        fails.append(f"from {start}: the last leg to the anchorage starts at {pts[-2]}, "
                     f"not from the north of the island")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
