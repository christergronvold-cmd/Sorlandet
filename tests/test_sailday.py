"""Sailing day: ask VesselFinder every ten minutes, not every hour.

17 December 2026, Mindelo: asked at 13:27 (moored), next at 14:33 - by then she was 1.2 nm
out at 5.8 knots. She went at about 14:15 and the notice went at 14:35. On the day she is
due to sail the gate now asks every VF_DEPART_MIN (10), and a shore fix that is merely
older than ten minutes does not send it to the satellites at ten credits.

Nothing here goes on the network; the clock and the server are both stand-ins.
"""
import contextlib
import io
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import update as U  # noqa: E402

fails = []


def check(label, got, want):
    if got != want:
        fails.append(f"{label}: got {got!r}, wanted {want!r}")


PLAN = [
    {"name": "Las Palmas", "lat": 28.145, "lon": -15.428, "arrive": "2026-11-18", "depart": "2026-12-04"},
    {"name": "Mindelo", "lat": 16.886, "lon": -24.990, "arrive": "2026-12-13", "depart": "2026-12-17"},
    {"name": "Noronha", "lat": -3.840, "lon": -32.410, "arrive": "2026-12-29", "depart": "2027-01-02"},
]
AT_QUAY = {"lat": 16.88642, "lon": -24.99675, "source": "foundation"}
TRACK = [{"t": "2026-12-16T12:00:00Z", "lat": 16.88642, "lon": -24.99675},
         {"t": "2026-12-17T12:00:00Z", "lat": 16.88642, "lon": -24.99675}]


def run(now, heard_min_ago, asked_min_ago, answer=None):
    """One pass through the gate. Returns (urls asked, log)."""
    keep = (U.get_json, U.VF_STATE, U.VF_KEY, U.VF_SAT, U.VF_INTERVAL, U.now_utc, U.today_iso)
    urls = []

    def server(url, timeout=30):
        urls.append(url)
        return answer(url) if answer else []
    U.get_json = server
    U.VF_KEY, U.VF_SAT, U.VF_INTERVAL = "k", "1", "240"
    U.now_utc = lambda: now
    U.today_iso = lambda: now.strftime("%Y-%m-%d")
    U.VF_STATE = Path(tempfile.mkdtemp()) / "vf.json"
    U.write_json(U.VF_STATE, {"credits": 9000, "expires": "2027-12-06 21:59:59",
                              "asked_utc": U.iso(now - timedelta(minutes=asked_min_ago)),
                              # her last paid answer: moored, as at 13:27 on the 17th
                              "fix_utc": U.iso(now - timedelta(minutes=heard_min_ago)),
                              "sog_kn": 0.0, "nav_status": 5})
    have = [dict(AT_QUAY, seen_utc=U.iso(now - timedelta(minutes=heard_min_ago)))]
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            track = [dict(TRACK[0], t=U.iso(now - timedelta(hours=8))),
                     dict(TRACK[0], t=U.iso(now - timedelta(minutes=heard_min_ago)))]
            U.fetch_from_vesselfinder(have, PLAN, track)
    finally:
        (U.get_json, U.VF_STATE, U.VF_KEY, U.VF_SAT, U.VF_INTERVAL,
         U.now_utc, U.today_iso) = keep
    return urls, buf.getvalue()


SAIL = datetime(2026, 12, 17, 14, 0, tzinfo=timezone.utc)
STAY = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)
ARRIVE = datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc)

check("the default is ten minutes", U.VF_DEPART_MIN, 10.0)

# Sailing day, heard 12 min ago: ask. 8 min ago: not yet.
urls, log = run(SAIL, 12, 12)
check("sailing day, 12 min quiet: asks", len(urls) > 0, True)
if "due to sail" not in log:
    fails.append(f"the log does not say why: {log!r}")
urls, _ = run(SAIL, 8, 8)
check("sailing day, 8 min quiet: waits", len(urls), 0)

# An ordinary port day keeps six hours; arrival day keeps the hour.
urls, _ = run(STAY, 30, 30)
check("ordinary port day, 30 min quiet: waits", len(urls), 0)
urls, _ = run(ARRIVE, 30, 30)
check("arrival day, 30 min quiet: waits (the hour still holds)", len(urls), 0)
urls, _ = run(ARRIVE, 65, 65)
check("arrival day, 65 min quiet: asks", len(urls) > 0, True)


# A shore fix 20 min old on sailing day: keep it, do not buy the satellites.
def shore_20_min_old(url):
    seen = SAIL - timedelta(minutes=20)
    return [{"AIS": {"MMSI": 257165000, "TIMESTAMP": seen.strftime("%Y-%m-%d %H:%M:%S UTC"),
                     "LATITUDE": 16.88642, "LONGITUDE": -24.99675, "SPEED": 0.0,
                     "COURSE": 0, "NAVSTAT": 5}}]


urls, log = run(SAIL, 25, 25, answer=shore_20_min_old)
check("one ask, shore only", len(urls), 1)
if any("sat=1" in u for u in urls):
    fails.append(f"a 20-minute shore fix sent it to the satellites: {urls}")

# The round's poll thread keeps going on sailing day, even after a position.
keep = (U.fetch_from_vesselfinder, U.read_json, U.VF_EMPTY_RETRY_MIN, U.today_iso, U.now_utc)
calls = []
U.today_iso = lambda: "2026-12-17"
U.now_utc = lambda: SAIL
U.read_json = lambda path, default=None: ({"asked_utc": "2026-12-17T13:00:00Z"}
                                          if path == U.VF_STATE else keep[1](path, default))


def fake_fetch(have, pp, tp):
    calls.append(1)
    return [{"seen_utc": f"2026-12-17T13:5{len(calls)}:00Z", "lat": 16.9, "lon": -25.0}]


U.fetch_from_vesselfinder = fake_fetch
U.VF_EMPTY_RETRY_MIN = 0.0005
pot = {}
try:
    U.poll_vesselfinder_while_empty(0.2, pot, threading.Lock(), PLAN, TRACK, threading.Event())
    if len(calls) < 2:
        fails.append(f"sailing day: the poll stopped after {len(calls)} call(s)")
    if len(pot) < 2:
        fails.append(f"sailing day: positions found did not all reach the round: {list(pot)}")
    calls.clear()
    U.today_iso = lambda: "2026-12-15"
    U.poll_vesselfinder_while_empty(0.2, {}, threading.Lock(), PLAN, TRACK, threading.Event())
    check("ordinary port day, last answer not empty: no polling", len(calls), 0)
finally:
    (U.fetch_from_vesselfinder, U.read_json, U.VF_EMPTY_RETRY_MIN,
     U.today_iso, U.now_utc) = keep

if fails:
    print("FAILURES")
    for f in fails:
        print(" -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
