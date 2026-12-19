"""A position that is older than the one we have never takes its place.

19 December 2026. Christer enters positions from MarineTraffic screenshots, and asked that
VesselFinder or any other source coming back with an OLDER position must not push a newer
one off the page. This runs the job's own main() with every source replaced, and looks at
the files it writes. Nothing goes on the network.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
os.environ["AISSTREAM_API_KEY"] = "fake"
import update as U  # noqa: E402

fails = []
NOW = U.now_utc().replace(microsecond=0)
at = lambda minutes: U.iso(NOW - timedelta(minutes=minutes))


def check(label, got, want):
    if got != want:
        fails.append(f"{label}: got {got!r}, wanted {want!r}")


def heard(minutes, lat, source):
    return {"lat": lat, "lon": -26.0, "sog_kn": 7.0, "cog_deg": 180, "heading_deg": None,
            "seen_utc": at(minutes), "source": source, "nav_status": 8}


def entered(minutes, lat):
    return {"t": at(minutes), "lat": lat, "lon": -26.0, "sog": 7.5, "cog": 181,
            "by": "marinetraffic"}


NOOP = lambda *a, **k: None
for name in ("collect_from_barentswatch", "collect_from_pelyr", "collect_from_ais_stream",
             "capture_frames", "write_source_check", "fetch_normals", "refresh_grids",
             "update_nearby_ships", "probe_cameras", "tell_him_she_moved",
             "tell_him_she_declared", "build_wake", "build_polar", "build_course",
             "build_ahead", "build_keel", "build_orbit", "build_shore", "build_pending",
             "capture_latest", "update_history", "bw_latest_position",
             "poll_vesselfinder_while_empty", "fetch_sun_moon"):
    assert hasattr(U, name), name
    setattr(U, name, NOOP)
U.live_watch = lambda *a, **k: None
U.fetch_weather = lambda *a, **k: {}
U.settle_weather = lambda w, p: {}
U.declared_log = lambda v: []
U.fetch_position_from_aisstream = lambda *a, **k: (None, [])
REAL_VF = U.fetch_from_vesselfinder


def round_(track, hand, free=(), paid=None, vf=None):
    """One round of the job. Returns the position published, the track times and the log."""
    d = Path(tempfile.mkdtemp())
    U.DATA = d
    U.TRACK, U.LATEST, U.RECOVERED = d / "track.json", d / "latest.json", d / "recovered.json"
    U.VF_STATE, U.MOVES = d / "vesselfinder.json", d / "moves.json"
    U.write_json(U.TRACK, {"points": track})
    U.write_json(U.RECOVERED, {"points": hand})
    U.write_json(d / "ports.json", {"ports": []})
    U.write_json(U.LATEST, {"position": heard(400, 12.0, "foundation")})
    U.fetch_from_foundation = lambda: list(free)
    U.fetch_from_vesselfinder = vf or (lambda *a: [paid] if paid else [])
    log = io.StringIO()
    with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
        U.main()
    return (json.loads(U.LATEST.read_text())["position"],
            [p["t"] for p in json.loads(U.TRACK.read_text())["points"]], log.getvalue())


U.VF_KEY = ""
old = [{"t": at(400), "lat": 12.0, "lon": -26.0, "sog": 7.0, "cog": 180}]

# VesselFinder answers with a position an hour older than the screenshot.
p, t, _ = round_(old, [entered(10, 11.0)], paid=heard(70, 11.2, "vesselfinder"))
check("older VesselFinder: the screenshot stays", (p["seen_utc"], p["lat"]), (at(10), 11.0))
check("...under its own name", p["source"], "marinetraffic")
check("...with its own speed, not worked out", (p["sog_kn"], p.get("sog_derived")), (7.5, False))
check("...and the older one still fills in the track", t, [at(400), at(70), at(10)])

# The same from a free source.
p, _, _ = round_(old, [entered(10, 11.0)], free=[heard(45, 11.1, "foundation")])
check("older free source: the screenshot stays", (p["seen_utc"], p["source"]),
      (at(10), "marinetraffic"))

# ...and the other way round: a newer answer does win.
p, t, _ = round_(old, [entered(70, 11.2)], paid=heard(10, 11.0, "vesselfinder"))
check("newer VesselFinder wins", (p["seen_utc"], p["source"]), (at(10), "vesselfinder"))
check("...and the screenshot stays in the track", t, [at(400), at(70), at(10)])

# An old screenshot entered late does not move her backwards either.
p, _, _ = round_(old + [{"t": at(5), "lat": 10.9, "lon": -26.0, "sog": 7.0, "cog": 180}],
                 [entered(60, 11.2)], free=[heard(5, 10.9, "foundation")])
check("a late, old screenshot does not win", (p["seen_utc"], p["source"]), (at(5), "foundation"))

# The real gate, with a screenshot the track has not got yet: nothing is bought.
asked = []
U.VF_KEY = "fake"
U._vf_balance = lambda r: None
U.get_json = lambda url, **k: asked.append(url)
_, _, log = round_(old, [entered(10, 11.0)], vf=REAL_VF)
check("no credit spent when the screenshot is fresh", asked, [])
_, _, log = round_(old, [], vf=REAL_VF)
check("(without it, she would have been asked for)", len(asked) > 0, True)
U.VF_KEY = ""

# A time misread into the future must not block everything after it.
p, t, log = round_(old, [entered(-120, 10.0)], paid=heard(10, 11.0, "vesselfinder"))
check("a future time is left out", (p["seen_utc"], at(-120) in t), (at(10), False))
check("...and said so", "in the future" in log, True)

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
