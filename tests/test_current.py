"""The router reckons with the ocean current, and motors across a calm.

On 21 December 2026, four degrees north of the equator in a dying trade wind, she held
south-south-east at four knots while the drawn line went south-west. The router had her in
still water - no South Equatorial Current setting her west - and becalmed under sail at two
knots, when a school ship with a schedule starts the engine. Nothing goes on the network.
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


depart = datetime(2026, 12, 21, 21, tzinfo=timezone.utc)


class Steady:
    def __init__(self, kn, frm):
        self.kn, self.frm = kn, frm

    def at(self, lat, lon, when):
        return self.kn, self.frm


class Water:
    """A current of kn knots setting towards `to`, everywhere."""
    def __init__(self, kn, to):
        self.kn, self.to = kn, to

    def at(self, lat, lon, when):
        return self.kn, self.to


# --- the current carries her ---------------------------------------------------------
# Wind on the beam for a run due south; three quarters of a knot setting west. (At a knot
# and a half she could not hold the line at all: every course she can steer with the wind
# in the east loses more to the west than it gains. That is the whole case for keeping the
# easting, and it is the router's to find, not this test's.)
start, goal = (4.0, -26.0), (0.0, -26.0)
still = SR.isochrone_route(start, goal, depart, Steady(14, 90), engine_below_kn=None)
west = SR.isochrone_route(start, goal, depart, Steady(14, 90), engine_below_kn=None,
                          current=Water(0.75, 270))
fair = SR.isochrone_route(start, goal, depart, Steady(14, 90), engine_below_kn=None,
                          current=Water(1.5, 180))
check("still water: reached", still.get("reached") is True)
check("cross current: reached", west.get("reached") is True)
check("a fair current gets her there sooner", fair["hours"] < still["hours"],
      f"({fair['hours']} h against {still['hours']} h)")
# With the water setting west she has to head up east of south to make good south.
first = next(p for p in west["points"] if p.get("course") is not None)
check("she heads up into a cross current", 90 < first["course"] < 180,
      f"(first course {first['course']})")
# ...and her speed over the ground is the sum of the two, not the polar alone.
leg = next(p for p in fair["points"] if p.get("sog") is not None)
check("speed over ground includes the current", leg["sog"] > SR.boat_speed(90, 14) + 1.0,
      f"({leg['sog']} kn)")


# --- the engine in a calm ------------------------------------------------------------
# Four knots of wind from dead ahead: under sail she cannot go there at all.
start, goal = (4.0, -26.0), (3.0, -26.0)
sail_only = SR.isochrone_route(start, goal, depart, Steady(4, 180), engine_below_kn=None,
                               max_hours=24)
engine = SR.isochrone_route(start, goal, depart, Steady(4, 180), max_hours=24,
                            engine_below_kn=7.0)
check("in a calm under sail alone she does not get there", sail_only.get("reached") is not True)
check("in a calm she motors there", engine.get("reached") is True)
legs = [p for p in engine["points"] if p.get("course") is not None]
check("the legs under engine are marked", legs and all(p.get("engine") for p in legs))
check("a leg under engine is no tack", engine["tacks"] == [], f"({engine['tacks']})")
check("motoring straight at the engine's speed",
      abs(engine["hours"] - 60 / SR.ENGINE_KN) < 3 + SR.TURN_COST_H,
      f"({engine['hours']} h for 60 nm)")

# In a proper breeze she sails, even if the engine would be as quick.
breeze = SR.isochrone_route((4.0, -26.0), (2.0, -26.0), depart, Steady(14, 90),
                            engine_below_kn=7.0)
# ...and by default she never motors: they sail the whole way, light air or not.
light = SR.isochrone_route((4.0, -26.0), (3.0, -26.0), depart, Steady(5, 90), max_hours=48)
check("by default she sails in light air", light.get("reached") is True
      and not any(p.get("engine") for p in light["points"]))
check("in a breeze she sails", not any(p.get("engine") for p in breeze["points"]))


# --- Open-Meteo's answer, read right -------------------------------------------------
nodes = [(4.0, -26.0), (4.0, -25.0), (5.0, -26.0), (5.0, -25.0)]
times = [(depart + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(0, 13)]


def blocks(unit, land=False):
    out = []
    for k, (la, lo) in enumerate(nodes):
        v = None if land and k == 0 else 2.778          # 2.778 km/h = 1.5 kn
        out.append({"latitude": la, "longitude": lo,
                    "hourly_units": {"ocean_current_velocity": unit,
                                     "ocean_current_direction": "°"},
                    "hourly": {"time": times,
                               "ocean_current_velocity": [v] * len(times),
                               "ocean_current_direction": [None if v is None else 270] * len(times)}})
    return out


f = SR.CurrentField.from_blocks(blocks("km/h"), nodes, [4.0, 5.0], [-26.0, -25.0], depart, 12)
kn, to = f.at(4.5, -25.5, depart + timedelta(hours=4))
check("km/h read as knots", abs(kn - 1.5) < 0.01, f"({kn})")
check("direction is where it flows to", abs(to - 270) < 0.5, f"({to})")
f = SR.CurrentField.from_blocks(blocks("km/h", land=True), nodes, [4.0, 5.0], [-26.0, -25.0],
                                depart, 12)
kn, _ = f.at(4.3, -25.7, depart)
check("a land node is skipped, not read as slack water", abs(kn - 1.5) < 0.01, f"({kn})")
check("an unknown unit gives no current",
      SR.CurrentField.from_blocks(blocks("furlongs"), nodes, [4.0, 5.0], [-26.0, -25.0],
                                  depart, 12) is None)
check("no answer gives no current",
      SR.CurrentField.from_blocks(None, nodes, [4.0, 5.0], [-26.0, -25.0], depart, 12) is None)

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
