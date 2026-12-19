#!/usr/bin/env python3
"""What is under the keel: the seabed along this leg, and the nearest Argo robot.

Writes data/keel.json. Two open sources, neither with a key:

  GEBCO 2020 seabed grid, through api.opentopodata.org (100 points a call, 1 call a second)
  Argo floats, through Ifremer's ERDDAP: robots that drift with the current, dive to about
  2,000 m and send what they measured by satellite when they come up.

update.py calls refresh() every round. It asks the network only when the file is for another
leg, or every REFRESH_H hours: the page works out where she is along the line itself.
"""
import csv
import io
import json
import math
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
TOPO = "https://api.opentopodata.org/v1/gebco2020"
ERDDAP = "https://erddap.ifremer.fr/erddap/tabledap/ArgoFloats.csv"
SAMPLES = 300           # along the whole leg: three calls
NEAR_PORT_NM = 10       # the leg starts at the last fix this close to the port she left
REFRESH_H = 6
BUDGET_S = 90           # all the calls together; the round has other things to do
FLOAT_DAYS = 12         # a float comes up about every ten days
LEVELS = [5, 25, 50, 75, 100, 125, 150, 200, 250, 300, 400, 500, 600, 700, 800, 1000,
          1200, 1400, 1600, 1800, 1950]


def nm(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2)
    return 2 * 3440.065 * math.asin(min(1, math.sqrt(h)))


_deadline = [None]


def get(url):
    left = _deadline[0] - time.monotonic() if _deadline[0] else 25
    if left < 1:
        raise TimeoutError("out of time for this round")
    req = urllib.request.Request(url, headers={"User-Agent": "ship-tracker/1.0"})
    with urllib.request.urlopen(req, timeout=min(25, left)) as r:
        return r.read().decode("utf-8")


def resample(line, n):
    """n points evenly spaced along the line, each [lat, lon, nm from the start]."""
    cum = [0.0]
    for a, b in zip(line, line[1:]):
        cum.append(cum[-1] + nm(a, b))
    out, k = [], 0
    for i in range(n):
        want = cum[-1] * i / (n - 1)
        while k < len(line) - 2 and cum[k + 1] < want:
            k += 1
        seg = cum[k + 1] - cum[k]
        f = (want - cum[k]) / seg if seg else 0
        a, b = line[k], line[k + 1]
        out.append([round(a[0] + f * (b[0] - a[0]), 4),
                    round(a[1] + f * (b[1] - a[1]), 4), round(want, 1)])
    return out


def leg_line(track, ports, ahead):
    """The track since the port she left, then the route ahead. Also the two port names."""
    names = [p["name"] for p in ports]
    i = names.index(ahead["to"])
    frm = ports[max(0, i - 1)]
    pts = [[p["lat"], p["lon"]] for p in track]
    near = [k for k, p in enumerate(pts) if nm(p, (frm["lat"], frm["lon"])) <= NEAR_PORT_NM]
    sailed = pts[near[-1]:] if near else pts[-1:]
    return sailed, sailed + [q for q in ahead["route"] if nm(q, sailed[-1]) > 0.5], frm["name"]


def depths(points):
    out = []
    for k in range(0, len(points), 100):
        if k:
            time.sleep(1.2)
        loc = "|".join(f"{p[0]},{p[1]}" for p in points[k:k + 100])
        res = json.loads(get(TOPO + "?" + urllib.parse.urlencode({"locations": loc})))
        out += [r["elevation"] for r in res["results"]]
    if len(out) != len(points):
        raise ValueError(f"asked for {len(points)} depths, got {len(out)}")
    return [None if e is None else max(0, round(-e)) for e in out]


def rows(url):
    r = list(csv.DictReader(io.StringIO(get(url))))
    return r[1:]                                   # the second line holds the units


def to_levels(prof):
    """[[metres, degrees]] at LEVELS, read off between the two measurements around each."""
    prof = sorted(prof)
    out = []
    for z in LEVELS:
        lo = [p for p in prof if p[0] <= z]
        hi = [p for p in prof if p[0] >= z]
        if not lo or not hi or hi[0][0] - lo[-1][0] > 150:
            continue
        a, b = lo[-1], hi[0]
        f = (z - a[0]) / (b[0] - a[0]) if b[0] > a[0] else 0
        out.append([z, round(a[1] + f * (b[1] - a[1]), 1)])
    return out


def nearest_float(ship, now):
    since = (now - timedelta(days=FLOAT_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    q = urllib.parse.quote
    for half in (4, 10):
        url = (f"{ERDDAP}?platform_number,cycle_number,time,latitude,longitude"
               f"&time{q('>=')}{since}"
               f"&latitude{q('>=')}{ship[0] - half}&latitude{q('<=')}{ship[0] + half}"
               f"&longitude{q('>=')}{ship[1] - half}&longitude{q('<=')}{ship[1] + half}"
               "&distinct()")
        try:
            found = rows(url)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:                    # ERDDAP's way of saying "no rows"
                continue
            raise
        found.sort(key=lambda r: nm(ship, (float(r["latitude"]), float(r["longitude"]))))
        for r in found[:5]:
            u = (f"{ERDDAP}?pres,temp,pres_qc,temp_qc"
                 f"&platform_number={q(chr(34) + r['platform_number'] + chr(34))}"
                 f"&cycle_number={r['cycle_number']}&time{q('>=')}{since}")
            prof = [[float(x["pres"]) * 0.99, float(x["temp"])] for x in rows(u)
                    if x["pres_qc"] in "12" and x["temp_qc"] in "12"
                    and "NaN" not in (x["pres"], x["temp"])]
            lev = to_levels(prof)
            if len(lev) < 8:
                continue
            return {"id": r["platform_number"], "t": r["time"],
                    "lat": round(float(r["latitude"]), 4),
                    "lon": round(float(r["longitude"]), 4),
                    "deepest_m": round(max(p[0] for p in prof)),
                    "readings": len(prof), "profile": lev}
    return None


def due(held, to, now):
    if not held or held.get("to") != to or not held.get("points"):
        return True
    try:
        made = datetime.strptime(held["generated_utc"], "%Y-%m-%dT%H:%M:%SZ")
    except (KeyError, ValueError):
        return True
    return now - made.replace(tzinfo=timezone.utc) >= timedelta(hours=REFRESH_H)


def refresh(force=False, now=None):
    """Rewrite data/keel.json when it is due. Returns True when it was written."""
    def load(name):
        try:
            return json.loads((DATA / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    now = now or datetime.now(timezone.utc)
    ahead, held = load("ahead.json"), load("keel.json")
    ports = (load("ports.json") or {}).get("ports") or []
    track = (load("track.json") or {}).get("points") or []
    if (not ahead or not ahead.get("route") or not track
            or ahead.get("to") not in [p["name"] for p in ports]):
        return False
    if not force and not due(held, ahead["to"], now):
        return False
    _deadline[0] = time.monotonic() + BUDGET_S
    sailed, line, frm = leg_line(track, ports, ahead)
    if len(line) < 2:
        return False
    pts = resample(line, SAMPLES)
    out = {"generated_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "from": frm, "to": ahead["to"],
           "points": [p + [d] for p, d in zip(pts, depths(pts))],
           "float": None, "source": "GEBCO 2020 via OpenTopoData; Argo via Ifremer"}
    try:
        out["float"] = nearest_float(sailed[-1], now)
    except Exception as exc:                       # the seabed is worth showing on its own
        print(f"  ! argo failed ({type(exc).__name__}: {exc})", file=sys.stderr)
        # Keep the robot we had, as long as it is still a recent one.
        f = (held or {}).get("float")
        if f and f["t"] >= (now - timedelta(days=FLOAT_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ"):
            out["float"] = f
    (DATA / "keel.json").write_text(json.dumps(out, separators=(",", ":")) + "\n",
                                    encoding="utf-8")
    f, d = out["float"], [p[3] for p in out["points"] if p[3] is not None]
    print(f"  -> keel: {frm} to {ahead['to']}, {pts[-1][2]} nm, deepest {max(d, default=0)} m;"
          f" robot {f['id'] if f else 'none'}")
    return True


if __name__ == "__main__":
    refresh(force=True)
