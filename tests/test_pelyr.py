"""Pelyr as a further AIS source, and the per-round tally that weighs the sources.

Pelyr's own protocol: key in an Authorization header, a subscription naming MMSI
numbers, and fixes as {"type": "position", "data": {...}}.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("AISSTREAM_API_KEY", "fake")
import update as U                                                   # noqa: E402

fails = []


def check(label, got, want):
    if got != want:
        fails.append(f"{label}: got {got!r}, wanted {want!r}")


class FakeWS:
    def __init__(self, msgs, log):
        self.q, self.log = list(msgs), log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def send(self, s):
        self.log.append(("send", json.loads(s)))

    def recv(self, timeout=None):
        if self.q:
            return self.q.pop(0)
        time.sleep(0.01)
        raise TimeoutError


def opener(msgs, log):
    def connect(url, **kw):
        log.append(("connect", url, kw))
        return FakeWS(msgs, log)
    return connect


def run(msgs, log, seconds=1):
    pot, lock = {}, threading.Lock()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        U.collect_from_pelyr(seconds, pot, lock, connect=opener(msgs, log))
    return pot, buf.getvalue()


ours = int(U.MMSI)
msgs = [
    json.dumps({"type": "welcome", "sources": []}),
    json.dumps({"type": "heartbeat", "feed": "ok"}),
    json.dumps({"type": "position", "id": "1-0", "license": "100",
                "data": {"mmsi": 230123456, "lat": 60.1, "lon": 24.9, "rx_ts": "2026-12-10T10:00:00Z"}}),
    json.dumps({"type": "position", "id": "2-0", "license": "100",
                "data": {"mmsi": ours, "msg_type": 1, "lat": 3.851234, "lon": -32.41, "sog": 7.2,
                         "cog": 225.0, "heading": 511, "nav_status": 8,
                         "rx_ts": "2026-12-30T10:11:12Z", "destination": "FERNANDO DE NORONHA",
                         "draught": 5.0, "eta": "12-31T08:00"}}),
]

# No key: nothing is opened.
os.environ.pop("PELYR_API_KEY", None)
log = []
pot, out = run(msgs, log)
check("no key, no connection", log, [])
if "no PELYR_API_KEY" not in out:
    fails.append(f"no key should be said in the log: {out!r}")

os.environ["PELYR_API_KEY"] = "pk_test"
U.HEARD.clear()
log = []
pot, out = run(msgs, log)
check("address", log[0][1], "wss://stream.pelyr.com/v1/stream")
check("key in the header", log[0][2].get("additional_headers"), {"Authorization": "Bearer pk_test"})
check("names itself", log[0][2].get("user_agent_header"), U.USER_AGENT)
sub = log[1][1]
check("subscribes to her MMSI", (sub.get("type"), sub.get("mmsi")), ("subscribe", [ours]))
check("only her fix in the pot", list(pot), ["2026-12-30T10:11:12Z"])
pt = pot.get("2026-12-30T10:11:12Z") or {}
check("position", (pt.get("lat"), pt.get("lon")), (3.85123, -32.41))
check("source", pt.get("source"), "pelyr.com")
check("heading 511 is no heading", pt.get("heading_deg"), None)
check("nav status", pt.get("nav_status"), 8)
check("destination", pt.get("destination"), "FERNANDO DE NORONHA")
check("ETA as the page writes it", pt.get("eta_text"), "31.12 08:00")
check("tally", U.HEARD.get("Pelyr"), {"n": 1, "newest": "2026-12-30T10:11:12Z",
                                      "connected": True, "frames": 4})

# An error frame ends the listening at once and does not break the round.
log = []
t0 = time.time()
pot, out = run([json.dumps({"type": "error", "code": "stream_capability_missing"})], log, seconds=5)
if time.time() - t0 > 3:
    fails.append("an error frame should stop the listener, not wait out the window")
if "stream_capability_missing" not in out:
    fails.append(f"the error should be logged: {out!r}")


# A connection that will not open is logged, never raised.
def broken(url, **kw):
    raise OSError("connection refused")


buf = io.StringIO()
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    U.collect_from_pelyr(1, {}, threading.Lock(), connect=broken)
if "connection refused" not in buf.getvalue():
    fails.append("a refused connection should be logged")
row = U.HEARD.get("Pelyr") or {}
check("a refused connection is told apart from silence",
      (row.get("connected"), "connection refused" in (row.get("error") or "")), (False, True))

# A dropped stream is joined again and the round goes on - 07:22 on 10 December lost the
# rest of a round with her under the Cape Verde receivers.
class Dropping(FakeWS):
    def recv(self, timeout=None):
        if self.q:
            return self.q.pop(0)
        raise ConnectionError("no close frame received or sent")


def fix(t):
    return json.dumps({"type": "position", "data": {"mmsi": ours, "lat": 17.0, "lon": -24.8,
                                                     "rx_ts": t}})


conns = []


def flaky(url, **kw):
    conns.append(url)
    if len(conns) == 1:
        return Dropping([fix("2026-12-10T07:20:00Z")], [])
    return FakeWS([fix("2026-12-10T07:25:00Z")], [])


real_sleep = U.time.sleep
U.time.sleep = lambda s: None
U.HEARD.clear()
pot = {}
buf = io.StringIO()
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    U.collect_from_pelyr(1, pot, threading.Lock(), connect=flaky)
U.time.sleep = real_sleep
check("joined again after the drop", len(conns) >= 2, True)
check("both fixes kept", sorted(pot), ["2026-12-10T07:20:00Z", "2026-12-10T07:25:00Z"])
check("the drop is counted", (U.HEARD.get("Pelyr") or {}).get("drops", 0) >= 1, True)

# A refusal is not a drop: it is not asked again and again.
conns.clear()


def refusing(url, **kw):
    conns.append(url)
    return FakeWS([json.dumps({"type": "error", "code": "key_revoked"})], [])


with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    U.collect_from_pelyr(2, {}, threading.Lock(), connect=refusing)
check("a refusal connects once", len(conns), 1)

# The per-round tally file keeps a rolling window.
with tempfile.TemporaryDirectory() as d:
    path = Path(d) / "source_check.json"
    U.SOURCE_CHECK_KEEP = 3
    for i in range(5):
        U.HEARD.clear()
        U.HEARD["Pelyr"] = {"n": i, "newest": None}
        U.write_source_check(path)
    rows = json.loads(path.read_text())["rounds"]
    check("keeps the last rounds", [r["heard"]["Pelyr"]["n"] for r in rows], [2, 3, 4])

src = (ROOT / ".github" / "workflows" / "update.yml").read_text()
if "PELYR_API_KEY: ${{ secrets.PELYR_API_KEY }}" not in src:
    fails.append("the workflow does not pass PELYR_API_KEY to update.py")
if "AIS data from Pelyr (" not in (ROOT / "index.html").read_text():
    fails.append("the page must carry Pelyr's credit line")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
