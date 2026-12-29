"""Wind and rain along her way: two days of her wake and the passage to the next port.

"Blir det for mye å utvide området til å gjelde ... ruten de er på eller skal ut på? Som
nå, hele veien til Suriname?" and then "Kan vi ikke beholde noe data for å kunne gå tilbake
i tid? Mange kommer på om morgenen og er nysgjerrige på hvordan seilasen har vært."
(29 December 2026)

The map's own grid is 300 x 300 nm round her, hourly. This is a belt BELT_HALF_NM either
side of the line she has sailed in the last two days and the line she will sail to the next
port, one point every STEP_NM, read every STEP_H hours from two days back to six days
ahead. Only wind speed and rain go in: the page paints them as colour under the map, and
nothing else here is drawn. For the hours already gone the numbers are the model's own best
account of what happened, which Open-Meteo hands back in the same call as the forecast.

About 300 points a time, refreshed every REFRESH_H hours or when the next port changes;
Open-Meteo's free allowance counts each point as a call, so that is some 1200 a day beside
the 1500 the map grid takes. A failed fetch keeps what we had.
"""
import json
import math
from datetime import datetime, timedelta, timezone

UA = "SorlandetVoyageTracker/1.0 (static family tracking page)"
BELT_HALF_NM = 150
STEP_NM = 40
STEP_H = 3
PAST_H = 48
AHEAD_H = 144
REFRESH_H = 6
CHUNK = 100                 # points per request; keeps the URL well under any limit
MAX_POINTS = 600            # a long passage is thinned rather than allowed to eat the day's calls
Z = "%Y-%m-%dT%H:%M:%SZ"


def _xy(lat, lon, lat0):
    """Nautical miles on a flat sheet round lat0 - plenty for distances of a few hundred nm."""
    return lon * 60 * math.cos(math.radians(lat0)), lat * 60


def _seg_nm(p, a, b):
    (px, py), (ax, ay), (bx, by) = p, a, b
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    t = 0 if L == 0 else max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / L))
    return math.hypot(px - ax - t * dx, py - ay - t * dy)


def belt(path, half_nm=BELT_HALF_NM, step_nm=STEP_NM):
    """Points of a regular lattice that lie within half_nm of the path [(lat, lon), ...].

    The lattice is fixed to whole multiples of the step from the equator and Greenwich, not
    to the path, so the same sea gets the same points from one run to the next."""
    if not path:
        return []
    lat0 = sum(p[0] for p in path) / len(path)
    dlat = step_nm / 60
    pad_lat = half_nm / 60
    lats = [p[0] for p in path]
    lons = [p[1] for p in path]
    pts = [_xy(a, b, lat0) for a, b in path]
    segs = list(zip(pts, pts[1:])) or [(pts[0], pts[0])]
    out = []
    for i in range(math.floor((min(lats) - pad_lat) / dlat), math.ceil((max(lats) + pad_lat) / dlat) + 1):
        lat = i * dlat
        if not -80 <= lat <= 80:
            continue
        # The spacing east-west is set by the row's own latitude, never by the path, so
        # each row is the same row whatever path it is laid along.
        cos = max(0.2, math.cos(math.radians(lat)))
        dlon, pad_lon = step_nm / (60 * cos), half_nm / (60 * cos)
        for j in range(math.floor((min(lons) - pad_lon) / dlon), math.ceil((max(lons) + pad_lon) / dlon) + 1):
            lon = j * dlon
            q = _xy(lat, lon, lat0)
            if min(_seg_nm(q, a, b) for a, b in segs) <= half_nm:
                out.append((round(lat, 3), round((lon + 180) % 360 - 180, 3)))
    return out


def axis(now):
    """The times kept: every STEP_H hours on the clock, PAST_H back to AHEAD_H ahead."""
    start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=PAST_H)
    start -= timedelta(hours=start.hour % STEP_H)
    out, t = [], start
    while t <= now + timedelta(hours=AHEAD_H):
        out.append(t.strftime("%Y-%m-%dT%H:%M"))
        t += timedelta(hours=STEP_H)
    return out


def fetch(points, times, get_json):
    """{ws, pr} per point on the given times, or None if any request fails."""
    import urllib.parse
    cells = []
    for k in range(0, len(points), CHUNK):
        part = points[k:k + CHUNK]
        params = {
            "latitude": ",".join(f"{a:.3f}" for a, _ in part),
            "longitude": ",".join(f"{b:.3f}" for _, b in part),
            "hourly": "wind_speed_10m,precipitation",
            "wind_speed_unit": "ms",
            "past_days": str(math.ceil(PAST_H / 24) + 1),
            "forecast_days": str(min(16, math.ceil(AHEAD_H / 24) + 1)),
            "timezone": "UTC",
        }
        data = get_json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params))
        if not data:
            return None
        blocks = data if isinstance(data, list) else [data]
        if len(blocks) != len(part):
            return None
        for (lat, lon), b in zip(part, blocks):
            h = b.get("hourly") or {}
            at = {t: n for n, t in enumerate(h.get("time") or [])}
            ws, pr = h.get("wind_speed_10m") or [], h.get("precipitation") or []
            pick = lambda arr, t: (None if at.get(t) is None or at[t] >= len(arr) or arr[at[t]] is None
                                   else round(float(arr[at[t]]), 1))
            cells.append({"lat": lat, "lon": lon,
                          "ws": [pick(ws, t) for t in times], "pr": [pick(pr, t) for t in times]})
    return cells


def thin(points, limit=MAX_POINTS):
    if len(points) <= limit:
        return points
    every = math.ceil(len(points) / limit)
    return points[::every]


def refresh(path, key, now, old, get_json):
    """The new file's contents, or None to keep the old one.

    path: [(lat, lon), ...] - her wake and her way ahead. key: what the belt is for (the
    next port), so a new passage is fetched at once rather than at the next refresh."""
    if old and old.get("key") == key and old.get("generated_utc"):
        age = now - datetime.strptime(old["generated_utc"], Z).replace(tzinfo=timezone.utc)
        if age < timedelta(hours=REFRESH_H):
            return None
    points = thin(belt(path))
    if not points:
        return None
    times = axis(now)
    cells = fetch(points, times, get_json)
    if not cells:
        print(f"  ! route weather: no answer for {len(points)} points - keeping what we had")
        return None
    print(f"  -> route weather: {len(cells)} points x {len(times)} times, towards {key}")
    return {"generated_utc": now.strftime(Z), "key": key, "source": "open-meteo",
            "step_hours": STEP_H, "times": times, "cells": cells}


if __name__ == "__main__":
    print(json.dumps(belt([(-3.83, -32.41), (5.82, -55.155)])[:5]), len(belt([(-3.83, -32.41), (5.82, -55.155)])))
