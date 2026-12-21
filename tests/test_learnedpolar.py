"""One learned wind angle must not stop the router working out a course.

The learned polar fell back on boat_speed, which asks the learned polar first. While nothing
had been learned that never mattered; with the first bin of eight hours it recursed until
Python gave up, and the map lost its sailing course. Nothing goes on the network.
"""
import contextlib
import io
import json
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import sailrouter as SR  # noqa: E402
import update as U  # noqa: E402

fails = []


def check(label, got, want):
    if got != want:
        fails.append(f"{label}: got {got!r}, wanted {want!r}")


d = Path(tempfile.mkdtemp())
day = lambda n: (U.now_utc() + timedelta(days=n)).strftime("%Y-%m-%d")
U.POLAR, U.COURSE, U.DATA = d / "polar.json", d / "course.json", d
# 150-160 degrees off a 12-16 knot wind, ten hours at 5.0-5.5 knots: one bin, learned.
U.write_json(U.POLAR, {"version": 1, "bins": {
    "15|3": {"n": 10, "h": [0] * 10 + [10] + [0] * 17}}})
U.write_json(d / "ports.json", {"ports": [
    {"name": "North", "lat": 12.0, "lon": -26.0, "arrive": day(-9), "depart": day(-3)},
    {"name": "South", "lat": 4.0, "lon": -29.0, "arrive": day(8), "depart": day(12)}]})
track = [{"t": U.iso(U.now_utc() - timedelta(hours=h)), "lat": 8.0 + h / 12, "lon": -26.0,
          "sog": 7.0, "cog": 180} for h in (48, 24, 0)]


class Wind:
    """A steady fourteen knots from the north-east."""
    def __getattr__(self, name):
        return getattr(real, name)

    @classmethod
    def fetch(cls, box, depart, horizon, get):
        def answer(url, **k):
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(url).query)
            times = [(depart + timedelta(hours=3 * i)).strftime("%Y-%m-%dT%H:00")
                     for i in range(horizon // 3 + 4)]
            n = len(q["latitude"][0].split(","))
            hourly = {"time": times}
            for v in (q.get("hourly") or [""])[0].split(","):
                hourly[v] = [45.0 if "direction" in v else 14.0] * len(times)
            return [{"latitude": float(a), "longitude": float(b), "hourly": hourly}
                    for a, b in zip(q["latitude"][0].split(","), q["longitude"][0].split(","))]
        return fetch(box, depart, horizon, answer)


real, fetch = SR.WindField, SR.WindField.fetch
SR.WindField = Wind
# Still water: the current has a test of its own (test_current.py), and this one stays off
# the network.
SR.CurrentField.fetch_like = classmethod(lambda cls, *a, **k: None)
log = io.StringIO()
with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
    U.build_course(8.0, -26.0, track)
course = json.loads(U.COURSE.read_text()) if U.COURSE.exists() else {}
check("a course came out", (course.get("to"), course.get("reached")), ("South", True))
if not course:
    fails.append("the log said: " + log.getvalue().strip()[:300])

check("the learned angle is used", SR.boat_speed(155, 14), 5.25)
check("the others come from the built-in polar", SR.boat_speed(130, 14), 7.5)
check("nothing inside the no-go zone", SR.boat_speed(40, 14), 0.0)
SR.use_learned_polar(None)
check("without a learned polar it is the built-in one", SR.boat_speed(155, 14),
      SR.builtin_speed(155, 14))

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
