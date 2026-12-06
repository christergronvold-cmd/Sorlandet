"""Spend the VesselFinder credits by 29 May - all of them, and not before.

23 November 2026. The account was topped up to 9,572 credits for the rest of the voyage,
and "det er ikke noe poeng å sitte igjen med mange kreditter når de er i havn 29. mai".
So the spacing at sea is no longer a fixed four hours: it is the balance, less a reserve
and what the port days will cost, spread over the sea days left in the plan - clamped to
between two and six hours. And the interval follows it, because asking every three hours
with interval=240 would buy back the position bought three hours before.

Nothing here goes on the network; the clock and the server are both stand-ins.
"""
import contextlib
import io
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import update as U  # noqa: E402

fails = []
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)       # Las Palmas -> Mindelo
U.now_utc = lambda: NOW
U.today_iso = lambda: NOW.strftime("%Y-%m-%d")

PLAN = [
    {"name": "Las Palmas", "lat": 28.145, "lon": -15.428, "arrive": "2026-11-18", "depart": "2026-12-04"},
    {"name": "Mindelo", "lat": 16.886, "lon": -24.990, "arrive": "2026-12-13", "depart": "2026-12-17"},
    {"name": "Noronha", "lat": -3.840, "lon": -32.410, "arrive": "2026-12-29", "depart": "2027-01-02"},
    {"name": "Home", "lat": 58.14, "lon": 7.99, "arrive": "2027-01-20", "depart": "2027-01-20"},
]


def check(label, got, want):
    if got != want:
        fails.append(f"{label}: got {got!r}, wanted {want!r}")


# ---- 1. the days left ------------------------------------------------------------------
sea, port = U._voyage_days_left(PLAN, datetime(2027, 1, 21, tzinfo=timezone.utc))
# 10 Dec 12:00 -> 13 Dec: 2.5 at sea; Mindelo 13-18: 5 in port; 18-29: 11 at sea;
# Noronha 29 Dec - 3 Jan: 5 in port; 3-20 Jan: 17 at sea; Home 20 Jan: 1 in port.
check("sea days left", round(sea, 1), 30.5)
check("port days left", round(port, 1), 11.0)

# ---- 2. the spacing follows the balance ------------------------------------------------
receipt = {"credits": 3000, "expires": "2027-12-06 21:59:59"}
h, line = U.vf_sea_spacing_h(receipt, PLAN)
# (3000 - 300 - 11*10) / 11 / 30.5 = 7.72 asks a day -> 3.1 h
check("3000 credits over 30.5 sea days", round(h, 1), 3.1)
if "3000 credits" not in line or "30 sea days" not in line and "31 sea days" not in line:
    fails.append(f"the log line does not show the sum: {line!r}")
check("a large balance: as often as allowed, no more", U.vf_sea_spacing_h({"credits": 50000}, PLAN)[0],
      U.VF_SEA_MIN_H)
# A thin balance is spent as seldom as the sum says, up to once a day - not every six
# hours regardless, which is how it would have run dry before Kristiansand.
check("a small balance: as seldom as the sum says", U.vf_sea_spacing_h({"credits": 600}, PLAN)[0],
      U.VF_SEA_POOR_H)
check("an empty balance: once a day", U.vf_sea_spacing_h({"credits": 0}, PLAN)[0],
      U.VF_SEA_POOR_H)
check("between: past six hours when the sum needs it",
      round(U.vf_sea_spacing_h({"credits": 1200}, PLAN)[0], 1),
      round(24 / ((1200 - U.VF_RESERVE - 11 * U.VF_PORT_DAY_COST) / U.VF_ASK_COST / 30.5), 1))
check("no balance on record: the old four hours", U.vf_sea_spacing_h({}, PLAN)[0], U.VF_SEA_H)
check("no plan: the old four hours", U.vf_sea_spacing_h({"credits": 3000}, [])[0], U.VF_SEA_H)
more = U.vf_sea_spacing_h({"credits": 4000}, PLAN)[0]
less = U.vf_sea_spacing_h({"credits": 2000}, PLAN)[0]
if not (more < h < less):
    fails.append(f"more credits must mean asking more often: 4000->{more:.1f} h,"
                 f" 3000->{h:.1f} h, 2000->{less:.1f} h")
# Credits that lapse before she is home are spent before they lapse.
early = U.vf_sea_spacing_h({"credits": 3000, "expires": "2026-12-31 21:59:59"}, PLAN)[0]
if not early < h:
    fails.append(f"credits lapsing on 31 Dec should be spent faster: {early:.1f} h vs {h:.1f} h")

# ---- 3. in the fetcher: the wait and the interval both follow it -----------------------
FAR = {"lat": 22.0, "lon": -20.0, "source": "foundation"}          # between the islands
MINDELO_NEAR = {"lat": 16.90, "lon": -25.00, "source": "foundation"}


def run(credits, heard_h_ago, where=FAR):
    keep = (U.get_json, U.VF_STATE, U.VF_KEY, U.VF_SAT, U.VF_INTERVAL)
    urls = []
    U.get_json = lambda url, timeout=30: (urls.append(url), [])[1]
    U.VF_KEY, U.VF_SAT, U.VF_INTERVAL = "k", "1", "240"
    U.VF_STATE = Path(tempfile.mkdtemp()) / "vf.json"
    U.write_json(U.VF_STATE, {"credits": credits, "expires": "2027-12-06 21:59:59"})
    have = [dict(where, seen_utc=U.iso(NOW - timedelta(hours=heard_h_ago)))]
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            U.fetch_from_vesselfinder(have, PLAN, [])
    finally:
        U.get_json, U.VF_STATE, U.VF_KEY, U.VF_SAT, U.VF_INTERVAL = keep
    return urls, buf.getvalue()


# 3000 credits: every 3.1 h. Heard 3.5 h ago -> ask; 2.5 h ago -> not yet.
urls, log = run(3000, 3.5)
if not urls:
    fails.append(f"3.5 h of silence with a 3.1 h budget, and no request: {log!r}")
else:
    iv = parse_qs(urlparse(urls[0]).query).get("interval")
    if iv != ["209"]:
        fails.append(f"at sea the interval should stop just short of the last fix heard"
                     f" (3.5 h = 210 min -> 209), not stay at 240 - it would buy back the"
                     f" last position: {iv}")
if "every 3.1 h at sea" not in log:
    fails.append(f"the log does not say what the budget allows: {log!r}")
urls, _ = run(3000, 2.5)
check("2.5 h of silence with a 3.1 h budget: no request", len(urls), 0)

# 1200 credits: about every 10 h - past the old six-hour ceiling, because the sum says so.
# Heard 7 h ago -> wait (the old ceiling would have bought one); 11 h ago -> ask, and the
# interval stays at its 240 ceiling.
urls, _ = run(1200, 7)
check("7 h of silence with a 10 h budget: no request", len(urls), 0)
urls, _ = run(1200, 11)
iv = parse_qs(urlparse(urls[0]).query).get("interval") if urls else None
check("with a long spacing the interval stays at the 240 ceiling", iv, ["240"])
# 6 December: the last ask came back empty - VesselFinder had heard nothing newer either.
# It cost nothing, so ask again within minutes, not after the whole 3.1 h spacing.
def run_after_empty(heard_h_ago, asked_h_ago):
    keep = U.read_json
    asked = U.iso(NOW - timedelta(hours=asked_h_ago))
    rec = {"credits": 3000, "expires": "2027-12-06 21:59:59", "asked_utc": asked,
           "nothing_new_utc": asked}
    U.read_json = lambda path, default=None: dict(rec) if path == U.VF_STATE else keep(path, default)
    try:
        return run(3000, heard_h_ago)
    finally:
        U.read_json = keep


urls, log = run_after_empty(5, 0.5)
check("an empty answer 30 min ago, heard 5 h ago: ask again", len(urls) > 0, True)
iv = parse_qs(urlparse(urls[0]).query).get("interval") if urls else None
check("after an empty answer the interval still reaches back to the last fix", iv, ["240"])
urls, _ = run_after_empty(5, 0.05)
check("an empty answer 3 min ago: not yet", len(urls), 0)
urls, _ = run_after_empty(5, 0.1)
check("an empty answer 6 min ago: ask again - it was free", len(urls) > 0, True)

# ...and the round gives it the chance: a poll while it listens, which stops at the first
# position and does nothing at all while the last answer was not empty.
import threading  # noqa: E402
keep = (U.fetch_from_vesselfinder, U.read_json, U.VF_EMPTY_RETRY_MIN)
calls = []
answers = [[], [], [{"seen_utc": "2026-12-10T11:58:00Z", "lat": 1, "lon": 2}]]
state = {"asked_utc": "2026-12-10T11:00:00Z", "nothing_new_utc": "2026-12-10T11:00:00Z"}
U.read_json = lambda path, default=None: dict(state) if path == U.VF_STATE else keep[1](path, default)
U.fetch_from_vesselfinder = lambda have, pp, tp: (calls.append(1), answers.pop(0))[1]
U.VF_EMPTY_RETRY_MIN = 0.001
pot = {}
try:
    U.poll_vesselfinder_while_empty(5, pot, threading.Lock(), [], [], threading.Event())
    check("polls until the first position, then stops", len(calls), 3)
    check("the position found goes into the round", list(pot), ["2026-12-10T11:58:00Z"])
    calls.clear()
    state = {"asked_utc": "2026-12-10T11:00:00Z", "nothing_new_utc": "2026-12-10T10:00:00Z"}
    U.poll_vesselfinder_while_empty(5, {}, threading.Lock(), [], [], threading.Event())
    check("the last answer had a position: no polling, normal spacing", len(calls), 0)
finally:
    U.fetch_from_vesselfinder, U.read_json, U.VF_EMPTY_RETRY_MIN = keep

# 600 credits: nothing to spare after the port days and the reserve - once a day.
urls, _ = run(600, 20)
check("20 h of silence with a balance at its floor: no request", len(urls), 0)

# Near a port the cadence is set by what she is doing, not by the sea budget - so the
# reserve needs its own floor there, or the half-hourly close-in asks would spend it.
urls, _ = run(9000, 8, MINDELO_NEAR)
check("near Mindelo, 8 h of silence, plenty of credits: ask", len(urls) > 0, True)
urls, log = run(250, 8, MINDELO_NEAR)
check("near Mindelo, 8 h of silence, down to the reserve: once a day only", len(urls), 0)
if "down to 250 credits" not in log:
    fails.append(f"the log does not say why it held back at the reserve: {log[-300:]!r}")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
