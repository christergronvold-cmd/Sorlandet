"""The line ahead moves with the speed she reports, from AIS or a MarineTraffic screenshot.

26 December 2026, half a degree north of the equator: after a night becalmed, her 24-hour
made-good rate was 1.2 knots, and the slider had her eleven miles on in a day while she was
reporting five. Nothing goes on the network.
"""
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import update as U  # noqa: E402

fails = []


def check(label, ok, detail=""):
    if not ok:
        fails.append(f"{label} {detail}".strip())


ago = lambda h: U.iso(U.now_utc() - timedelta(hours=h))
ROUTE = [(0.5019, -28.5341), (0.3871, -28.6366), (0.2221, -28.7815), (-3.835, -32.41)]

# A screenshot twenty minutes ago: 4.9 kn on 187, the route opening on about 222.
pts = [{"t": ago(20), "lat": 0.66, "lon": -28.50, "sog": 1.4, "cog": 193},
       {"t": ago(0.3), "lat": 0.50, "lon": -28.53, "sog": 4.9, "cog": 187, "by": "marinetraffic"}]
r = U.reported_rate(pts, ROUTE)
check("a fresh screenshot is used", r is not None and r["by"] == "marinetraffic", f"({r})")
check("only the part along the route counts", r and 3.8 < r["kn"] < 4.2, f"({r and r['kn']})")

# Straight down the route it is the whole speed.
on = [{"t": ago(0.5), "lat": 0.5, "lon": -28.53, "sog": 5.0,
       "cog": round(U.bearing(ROUTE[0], ROUTE[2]))}]
r = U.reported_rate(on, ROUTE)
check("along the route it is all of it", r and abs(r["kn"] - 5.0) < 0.1, f"({r and r['kn']})")

# AIS counts as well, and without a course the speed is taken as it is.
r = U.reported_rate([{"t": ago(1), "lat": 0.5, "lon": -28.53, "sog": 3.0, "cog": None}], ROUTE)
check("AIS without a course", r and r["kn"] == 3.0 and r["by"] == "ais", f"({r})")

# A speed the job worked out itself is not a report; the one before it is.
r = U.reported_rate([{"t": ago(2), "lat": 0.6, "lon": -28.5, "sog": 4.0, "cog": None},
                     {"t": ago(0.2), "lat": 0.5, "lon": -28.53, "sog": 9.0, "cog": None, "d": 1}],
                    ROUTE)
check("a worked-out speed is skipped", r and r["sog"] == 4.0, f"({r})")

# Too old: nothing, and the made-good rate takes over.
check("an old report is not used", U.reported_rate(
    [{"t": ago(U.REPORTED_FRESH_H + 1), "lat": 0.5, "lon": -28.53, "sog": 5.0, "cog": 220}],
    ROUTE) is None)
check("no track, no report", U.reported_rate([], ROUTE) is None)

# Paced on it: the first hours are drawn at the reported rate, not at yesterday's calm, and
# she still lands on the day the plan has her due.
legs, plan_h = 358.7, 74.7
dist, basis, v0 = U.pace_along(legs, 4.0, plan_h, 10.0, hold_h=U.REPORTED_HOLD_H,
                               source="reported")
check("the basis says so", basis == "reported easing to the plan", f"({basis})")
check("six hours on she is where her reported speed puts her",
      abs(dist(6) - 24.0) < 0.1, f"({dist(6):.1f} nm)")
check("she still arrives when the plan says", abs(dist(plan_h) - legs) < 1.0,
      f"({dist(plan_h):.1f} of {legs} nm)")
check("a day on is far past the old eleven miles", dist(24) > 80, f"({dist(24):.1f} nm)")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
