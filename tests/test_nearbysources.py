"""Ships round her come from every stream, not only the first.

14 December 2026, at anchor off Mindelo: aisstream heard no ship round her for days and
the Ships button drew an empty sea. Pelyr and Open Waters have receivers there.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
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
        self.log.append(json.loads(s))

    def recv(self, timeout=None):
        if self.q:
            return self.q.pop(0)
        time.sleep(0.01)
        raise TimeoutError


HERE = (16.8864, -24.9968)
frames = [
    json.dumps({"type": "heartbeat", "feed": "ok"}),
    json.dumps({"type": "position", "data": {"mmsi": 263000001, "lat": 16.89, "lon": -24.99,
                                             "sog": 0.1, "cog": 360, "heading": 511,
                                             "rx_ts": "2026-12-14T10:00:00Z",
                                             "shipname": "TERRA NOVA", "shiptype": 37}}),
    json.dumps({"type": "position", "data": {"mmsi": int(U.MMSI), "lat": 16.886, "lon": -24.997,
                                             "rx_ts": "2026-12-14T10:00:00Z"}}),
    json.dumps({"type": "position", "data": {"mmsi": 263000002, "lat": 18.5, "lon": -24.99,
                                             "rx_ts": "2026-12-14T10:00:00Z"}}),
]
log = []
heard = {}
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    ships = U.fetch_nearby_pelyr("pk", *HERE, seconds=1, heard_about=heard,
                                 connect=lambda url, **kw: FakeWS(frames, log))
sub = log[0]
check("subscribes to a box round her", (sub["type"], len(sub["bbox"])), ("subscribe", 1))
box = sub["bbox"][0]
if not (box["south"] < HERE[0] < box["north"] and box["west"] < HERE[1] < box["east"]):
    fails.append(f"the box does not hold her: {box}")
check("one ship: not her, not the one 96 nm off", [x["mmsi"] for x in ships or []], ["263000001"])
if ships:
    x = ships[0]
    check("name and type from the same frame", (x["name"], x["type_code"]), ("TERRA NOVA", 37))
    check("511 and 360 are no heading and no course", (x["heading"], x["cog"]), (None, None))
check("names remembered", heard.get("263000001", {}).get("name"), "TERRA NOVA")

with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    refused = U.fetch_nearby_pelyr("pk", *HERE, seconds=1, connect=lambda url, **kw: FakeWS(
        [json.dumps({"type": "error", "code": "key_revoked"})], []))
check("a refusal is None, so the old list stands", refused, None)

# Merging: per ship the newest fix, and a name from whichever source had one.
a = [{"mmsi": "1", "name": None, "type": None, "type_code": None, "t": "2026-12-14T10:05:00Z",
      "lat": 1, "lon": 1, "nm": 2.0}]
b = [{"mmsi": "1", "name": "OLD NAME", "type": "Sailing", "type_code": 36,
      "t": "2026-12-14T10:00:00Z", "lat": 0, "lon": 0, "nm": 3.0},
     {"mmsi": "2", "name": "B", "type": None, "type_code": None, "t": "2026-12-14T10:00:00Z",
      "lat": 0, "lon": 0, "nm": 1.0}]
m = U.merge_nearby([a, b])
check("nearest first", [x["mmsi"] for x in m], ["2", "1"])
one = [x for x in m if x["mmsi"] == "1"][0]
check("newest fix wins", (one["t"], one["nm"]), ("2026-12-14T10:05:00Z", 2.0))
check("name filled from the other source", (one["name"], one["type_code"]), ("OLD NAME", 36))

# The whole round: aisstream hears nothing, Pelyr hears a ship - the ship is drawn.
os.environ["PELYR_API_KEY"] = "pk"
os.environ.pop("OPENWATERS_API_KEY", None)
U.NEARBY = Path(tempfile.mkdtemp()) / "nearby_ships.json"
U.ship_photo_ids = lambda known, mmsis: 0
U.fetch_nearby_ships = lambda *a, **k: []
U.fetch_nearby_pelyr = lambda key, lat, lon, heard_about=None, **k: ships
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    U.update_nearby_ships("fake", *HERE)
out = json.loads(U.NEARBY.read_text())
check("drawn from Pelyr", [x["mmsi"] for x in out["ships"]], ["263000001"])
check("counted by source", out.get("by_source"), {"aisstream.io": 0, "pelyr.com": 1})

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
