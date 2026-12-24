"""Near her, the course steers by the same fine wind grid the map draws its arrows from.

On 24 December 2026, a degree and a half north of the equator, the routing field had nodes
2.25 degrees apart and averaged the north-east and south-east trades into an easterly. The
arrows on the map, from the 9 x 9 grid in wind.json, said something else, and the line drawn
over them did not match. Nothing goes on the network.
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import sailrouter as SR  # noqa: E402

fails = []


def check(label, ok, detail=""):
    if not ok:
        fails.append(f"{label} {detail}".strip())


t0 = datetime(2026, 12, 24, 6, tzinfo=timezone.utc)
times = [(t0 + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in range(0, 25)]


def grid(ws_ms=5.0, frm=160.0, holes=()):
    cells = []
    for i in range(9):
        for j in range(9):
            la, lo = -0.5 + i * 0.6, -30.0 + j * 0.6
            hole = (i, j) in holes
            cells.append({"lat": round(la, 3), "lon": round(lo, 3),
                          "ws": [None if hole else ws_ms] * len(times),
                          "wd": [None if hole else frm] * len(times)})
    return {"times": times, "cells": cells}


class Coarse:
    """The coarse field's averaged easterly."""
    def at(self, lat, lon, when):
        return 9.0, 90.0


g = SR.GridField.from_json(grid())
check("the grid is read", g is not None)
kn, frm = g.at(2.0, -27.5, t0 + timedelta(hours=3))
check("m/s read as knots", abs(kn - 5.0 * 3600 / 1852) < 0.05, f"({kn:.2f})")
check("direction is where it blows from", abs(frm - 160) < 0.5, f"({frm:.1f})")
check("spacing is the grid's own", abs(g.spacing - 0.6) < 0.05, f"({g.spacing})")

b = SR.BlendedField(Coarse(), g)
inside = b.at(2.0, -27.5, t0 + timedelta(hours=3))
check("well inside the grid the fine wind is used", abs(inside[1] - 160) < 0.5, f"({inside})")
outside = b.at(-3.0, -32.0, t0 + timedelta(hours=3))
check("outside it the coarse field is used", outside == (9.0, 90.0), f"({outside})")
edge = b.at(-0.35, -27.5, t0 + timedelta(hours=3))
check("at the edge it eases between the two", 90 < edge[1] < 160, f"({edge})")
late = b.at(2.0, -27.5, t0 + timedelta(hours=30))
check("past the grid's last hour the coarse field is used", late == (9.0, 90.0), f"({late})")

# A cell with no wind (met.no leaves gaps) is skipped, not read as a calm.
h = SR.GridField.from_json(grid(holes={(4, 4)}))
kn, _ = h.at(-0.5 + 4 * 0.6, -30.0 + 4 * 0.6, t0)
check("a gap in the grid is not a calm", kn > 5, f"({kn:.2f})")
check("no grid, no field", SR.GridField.from_json(None) is None
      and SR.GridField.from_json({"times": [], "cells": []}) is None)

# The route follows it: in the fine grid's SSE wind her first leg is reckoned against
# that wind, not against the coarse easterly.
start, goal = (2.0, -27.5), (-3.85, -32.42)
coarse = SR.isochrone_route(start, goal, t0, Coarse())
fine = SR.isochrone_route(start, goal, t0, b)
first = lambda r: next(p for p in r["points"] if p.get("course") is not None)
check("the route takes the fine wind near her",
      abs(first(fine)["tws"] - 5.0 * 3600 / 1852) < 0.2
      and abs(abs(first(fine)["twa"]) - abs(((first(fine)["course"] - 160 + 180) % 360) - 180)) < 1,
      f"(first leg {first(fine)})")
check("both reach the port", coarse.get("reached") and fine.get("reached"))

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
