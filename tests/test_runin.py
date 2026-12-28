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


# 28 December 2026: from fifteen miles east the approach was dropped as a detour, the goal
# became the quay inside the mask, and the course wandered for two days without arriving.
for start, frm in [((-3.0, -31.2), 110), ((-3.9, -31.6), 90), ((-3.3, -31.9), 120),
                   ((-3.7083, -32.1733), 118), ((-3.9, -31.8), 60)]:
    ap = U.approach_waypoints(port, start)
    r = SR.isochrone_route(start, ap[0] if ap else goal, datetime.now(timezone.utc), Wind(frm),
                           is_sea=is_sea, step_h=3,
                           approach=(ap + [goal]) if ap else None)
    pts = [(p["lat"], p["lon"]) for p in r["points"]]
    # Every leg the router chose is open water, up to and including the leg to the sea
    # entrance. From there in it is the port's own fixed pilotage, which lies inside the
    # coarse mask by design.
    final = [i for i, p in enumerate(r["points"]) if p.get("final")]
    sea_part = pts[:final[0] + 1] if final else pts[:-1]
    for a, b in zip(sea_part, sea_part[1:]):
        if not SR.leg_clear(a, b, is_sea):
            fails.append(f"from {start}: the leg {a} -> {b} crosses the island")
    if [tuple(p) for p in pts[-len(ap) - 1:]] != [tuple(round(x, 4) for x in w)
                                                    for w in ap + [goal]]:
        fails.append(f"from {start}: the run in does not follow the approach {ap}: {pts}")
    if not r.get("reached"):
        fails.append(f"from {start}: never arrived")
    sailed = sum(SR.nm_between(a, b) for a, b in zip(pts, pts[1:]))
    shortest = SR.nm_between(start, ap[0]) + sum(SR.nm_between(a, b) for a, b in
                                                 zip(ap + [goal], (ap + [goal])[1:]))
    if sailed > shortest * 1.35 + 4:
        fails.append(f"from {start}: {sailed:.0f} nm sailed for {shortest:.0f} nm of way - "
                     f"it is wandering: {pts}")

# A quay inside the land mask, with no approach at all, is still reached.
r = SR.isochrone_route((-3.6, -31.9), goal, datetime.now(timezone.utc), Wind(110),
                       is_sea=is_sea, step_h=3)
if not r.get("reached") or (r["points"][-1]["lat"], r["points"][-1]["lon"]) != goal:
    fails.append(f"a quay inside the mask was never reached: {r.get('reached')}")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
