"""Open Waters takes over from aisstream, which shuts down on 31 December 2026.

aisstream said so itself in aisstream/issues#387 on 3 December 2026. Open Waters speaks
the same protocol at another address, so the same listener is simply pointed there.
"""
import contextlib
import io
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("AISSTREAM_API_KEY", "fake")
import update as U                                                   # noqa: E402

fails = []


def check(label, got, want):
    if got != want:
        fails.append(f"{label}: got {got!r}, wanted {want!r}")


DEC = datetime(2026, 12, 20, tzinfo=timezone.utc)
JAN = datetime(2027, 1, 1, 0, 0, 1, tzinfo=timezone.utc)


def names(now, ais, ow):
    for k, v in (("AISSTREAM_API_KEY", ais), ("OPENWATERS_API_KEY", ow)):
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    return [s["name"] for s in U.ais_streams(now)]


saved = {k: os.environ.get(k) for k in ("AISSTREAM_API_KEY", "OPENWATERS_API_KEY")}
check("December, both keys", names(DEC, "a", "o"), ["aisstream", "Open Waters"])
check("December, aisstream only", names(DEC, "a", None), ["aisstream"])
check("December, Open Waters only", names(DEC, None, "o"), ["Open Waters"])
check("January, both keys: aisstream is gone", names(JAN, "a", "o"), ["Open Waters"])
check("January, aisstream only: nothing left", names(JAN, "a", None), [])
check("blank keys count as none", names(DEC, "  ", " "), [])
os.environ["OPENWATERS_API_KEY"] = "tok"
ow = U.ais_streams(JAN)[0]
check("Open Waters address", ow["url"], "wss://ais.openwaters.io/v0/stream")
check("Open Waters key", ow["key"], "tok")


# The listener, pointed at Open Waters, with a fake socket: the confirmation frame Open
# Waters sends first must not be taken for a ship, and her fixes carry its name.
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


log = []
msgs = [
    json.dumps({"Message": {"CompressionEnabled": True}, "MessageType": "SubscriptionConfirmation"}),
    json.dumps({"MessageType": "PositionReport",
                "MetaData": {"MMSI": int(U.MMSI), "latitude": 3.85, "longitude": -32.41,
                             "time_utc": "2026-12-30 10:11:12.794168 +0000 UTC"},
                "Message": {"PositionReport": {"Latitude": 3.85, "Longitude": -32.41,
                                               "Sog": 7.2, "Cog": 225.0, "TrueHeading": 511}}}),
]


def connect(url, **kw):
    log.append(("connect", url, kw.get("user_agent_header")))
    return FakeWS(msgs, log)


# The listener imports websockets.sync.client.connect itself; hand it ours, whether or
# not the real package is installed here.
import types                                                        # noqa: E402
for name in ("websockets", "websockets.sync", "websockets.sync.client"):
    sys.modules[name] = types.ModuleType(name)
sys.modules["websockets.sync.client"].connect = connect
U.LISTEN_SECONDS = 1
buf = io.StringIO()
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    newest, pts = U.fetch_position_from_aisstream("tok", stream=ow)
check("connected to Open Waters", log[0][:2], ("connect", "wss://ais.openwaters.io/v0/stream"))
check("names itself", log[0][2], U.USER_AGENT)
check("subscribed with its key", log[1][1].get("APIKey"), "tok")
check("one fix, not two", len(pts), 1)
if newest:
    check("source", newest.get("source"), "openwaters.io")
    check("position", (newest["lat"], newest["lon"]), (3.85, -32.41))
    check("heading 511 is no heading", newest.get("heading_deg"), None)
else:
    fails.append("no position from Open Waters: " + buf.getvalue())

# A dropped connection is joined again, and what came before and after is kept.
def pos(t):
    return json.dumps({"MessageType": "PositionReport",
                       "MetaData": {"MMSI": int(U.MMSI), "latitude": 17.0, "longitude": -24.8,
                                    "time_utc": t},
                       "Message": {"PositionReport": {"Latitude": 17.0, "Longitude": -24.8}}})


class Dropping(FakeWS):
    def recv(self, timeout=None):
        if self.q:
            return self.q.pop(0)
        raise ConnectionError("no close frame received or sent")


conns = []


def flaky(url, **kw):
    conns.append(url)
    if len(conns) == 1:
        return Dropping([pos("2026-12-10 07:20:00 +0000 UTC")], [])
    return FakeWS([pos("2026-12-10 07:25:00 +0000 UTC")], [])


sys.modules["websockets.sync.client"].connect = flaky
real_sleep = U.time.sleep
U.time.sleep = lambda s: None
U.HEARD.clear()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    _, pts = U.fetch_position_from_aisstream("tok", stream=ow)
U.time.sleep = real_sleep
check("joined again after the drop", len(conns) >= 2, True)
check("both fixes kept", [p["seen_utc"] for p in pts], ["2026-12-10T07:20:00Z", "2026-12-10T07:25:00Z"])
check("the drop is counted", (U.HEARD.get("Open Waters") or {}).get("drops", 0) >= 1, True)

conns.clear()


def refusing(url, **kw):
    conns.append(url)
    return FakeWS([json.dumps({"error": "Api Key Is Not Valid"})], [])


sys.modules["websockets.sync.client"].connect = refusing
U.LISTEN_SECONDS = 2
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    U.fetch_position_from_aisstream("tok", stream=ow)
check("a refused key connects once", len(conns), 1)

# Two streams into one pot: the thread helper.
import threading                                                    # noqa: E402
pot, lock = {}, threading.Lock()
U.fetch_position_from_aisstream = lambda key, stream=None, **k: (None, [
    {"seen_utc": "2026-12-30T10:11:12Z", "source": stream["source"]}])
U.collect_from_ais_stream(ow, pot, lock)
check("thread fills the pot", list(pot), ["2026-12-30T10:11:12Z"])

src = (ROOT / ".github" / "workflows" / "update.yml").read_text()
if "OPENWATERS_API_KEY: ${{ secrets.OPENWATERS_API_KEY }}" not in src:
    fails.append("the workflow does not pass OPENWATERS_API_KEY to update.py")

for k, v in saved.items():
    if v is None:
        os.environ.pop(k, None)
    else:
        os.environ[k] = v

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
