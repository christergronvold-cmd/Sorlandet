"""The drawn course starts on the side she is on, and does not wear ship for nothing.

On 20 December 2026 she was running south at 181 degrees with the trade wind from 52, bound
for Fernando de Noronha, and the map drew her wearing round at once onto 260 and back onto
200 six hours later. The router had no idea which side she had the wind on, and a gybe cost
it nothing, so the order of the legs was arbitrary. Nothing goes on the network.
"""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import sailrouter as SR  # noqa: E402

fails = []


def check(label, ok, detail=""):
    if not ok:
        fails.append(f"{label} {detail}".strip())


class North:
    """Fourteen knots from due north, everywhere, always."""
    def at(self, lat, lon, when):
        return 14.0, 0.0


depart = datetime(2026, 12, 20, 18, tzinfo=timezone.utc)
start, goal = (10.0, -26.0), (4.0, -26.0)     # dead downwind: she has to gybe at least once

for course_now in (160.0, 200.0):
    r = SR.isochrone_route(start, goal, depart, North(), course_now=course_now)
    pts = [p for p in r["points"] if p.get("twa") is not None]
    side = 1 if course_now < 180 else -1          # 160: wind on one side, 200: the other
    check(f"steering {course_now:.0f}: reached", r.get("reached") is True)
    check(f"steering {course_now:.0f}: first leg on the side she is on", pts[0]["twa"] * side > 0,
          f"(twa {pts[0]['twa']})")
    check(f"steering {course_now:.0f}: no wearing to and fro", len(r["tacks"]) <= 3,
          f"({len(r['tacks'])} gybes)")

# Without a known course it must still work, and still not zig-zag.
r = SR.isochrone_route(start, goal, depart, North())
check("no course known: reached", r.get("reached") is True)
check("no course known: no wearing to and fro", len(r["tacks"]) <= 3, f"({len(r['tacks'])} gybes)")

# With the cost switched off it is free to zig-zag, which is what it used to do. Not an
# assertion about the answer, only that the knob exists and the route still comes back.
r = SR.isochrone_route(start, goal, depart, North(), turn_cost_h=0.0)
check("turn cost off: reached", r.get("reached") is True)

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
