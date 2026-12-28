#!/usr/bin/env python3
"""Weather routing for a square-rigged ship.

Given a wind forecast, a start, a goal and a departure time, work out the fastest
sailing route - which for a full-rigged ship means working out where she has to tack,
because she cannot point anywhere near the wind.

The method is isochrone routing. From the start, fan out across every heading she could
steer, advance each by one time step at the speed her sails would give in the wind
forecast for that place and hour, throw away all but the best position in each bearing
sector, and repeat. The frontier after n steps is the set of places she could reach in
n steps; the first one to reach the goal carries the fastest route back with it.

WHAT THIS IS NOT
----------------
The polar table below is an *estimate*. Sørlandet's real polars are not published, so the
numbers are built from what is known about her - 64 m, 1236 m² of sail, cruising around
5-8 knots, best runs low double figures - and from how square riggers behave in general:
useless close to the wind, fastest on a broad reach. Treat the routes as "this is where
the wind would push a ship like her", not as a navigator's plan.

She also does not always sail for speed. She is a school: there are sail drills, there is
standing on and off waiting for a berth, and on a leg with eleven days for a two-day
passage there is a great deal of time in hand. The fastest route is the interesting
comparison, not a prediction of what the master will choose.
"""

from __future__ import annotations

import heapq
import json
import math
import urllib.parse
import urllib.request
import ssl
from datetime import datetime, timedelta, timezone

# --------------------------------------------------------------------- the polar
# Rows are true wind angle in degrees (0 = wind dead ahead), columns are true wind speed
# in knots. Values are boat speed in knots. Below 60 degrees she cannot make progress at
# all under sail alone - that is the whole reason a square rigger tacks so widely.

TWA_ROWS = [0, 30, 50, 60, 70, 90, 110, 130, 150, 170, 180]
TWS_COLS = [4, 6, 8, 10, 14, 18, 24, 30, 40]

POLAR = {
    #        4kn  6kn  8kn 10kn 14kn 18kn 24kn 30kn 40kn
    0:     [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    30:    [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    50:    [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    60:    [0.4, 0.8, 1.4, 2.0, 2.9, 3.4, 3.6, 3.4, 2.6],
    70:    [0.7, 1.4, 2.2, 3.0, 4.1, 4.8, 5.0, 4.7, 3.6],
    90:    [1.2, 2.2, 3.3, 4.4, 6.0, 7.0, 7.6, 7.2, 5.6],
    110:   [1.5, 2.7, 4.0, 5.2, 7.1, 8.4, 9.4, 9.0, 7.0],
    130:   [1.6, 2.9, 4.2, 5.5, 7.5, 9.0, 10.2, 9.8, 7.6],
    150:   [1.5, 2.7, 3.9, 5.1, 7.0, 8.5, 9.8, 9.5, 7.4],
    170:   [1.2, 2.2, 3.2, 4.2, 5.8, 7.1, 8.3, 8.1, 6.4],
    180:   [1.1, 2.0, 3.0, 3.9, 5.4, 6.6, 7.8, 7.6, 6.0],
}

NO_GO = 58.0          # degrees off the true wind she cannot sail inside of
MAX_SPEED = 13.0      # a sanity ceiling; she has done better, briefly, running


def _interp(x: float, xs: list, ys: list) -> float:
    if x <= xs[0]:
        return ys[0]
    if x >= xs[-1]:
        return ys[-1]
    for i in range(1, len(xs)):
        if x <= xs[i]:
            f = (x - xs[i - 1]) / (xs[i] - xs[i - 1])
            return ys[i - 1] + (ys[i] - ys[i - 1]) * f
    return ys[-1]


_SPEED_CACHE: dict[tuple[int, int], float] = {}


# A polar learned from her own sailing, if one has been built. It is consulted first and
# only where it has enough hours behind it; everything else falls through to the table
# below. See polar.py - the point is that this can be switched on from the first day, when
# it changes nothing, and grows into the truth over a season.
_LEARNED = None


def use_learned_polar(speed_fn) -> None:
    """Give the router a speed(twa, tws) that prefers measured figures."""
    global _LEARNED
    _LEARNED = speed_fn
    _SPEED_CACHE.clear()


def builtin_speed(twa: float, tws: float) -> float:
    """The estimated polar alone, never the learned one.

    This is what a learned polar must fall back on. It used to be handed boat_speed, which
    asks the learned polar first - so from the day one wind angle had been learned, every
    other angle went round in a ring until Python gave up, and the map had no sailing
    course on the way to Fernando de Noronha in December 2026.
    """
    twa = abs(((twa + 180) % 360) - 180)          # fold onto 0..180
    if twa < NO_GO:
        return 0.0
    per_row = [_interp(tws, TWS_COLS, POLAR[r]) for r in TWA_ROWS]
    return min(MAX_SPEED, max(0.0, _interp(twa, TWA_ROWS, per_row)))


def boat_speed(twa: float, tws: float) -> float:
    """Speed through the water at a true wind angle and speed, in knots."""
    twa = abs(((twa + 180) % 360) - 180)          # fold onto 0..180
    if twa < NO_GO:
        return 0.0
    key = (int(twa + 0.5), int(tws * 2 + 0.5))
    hit = _SPEED_CACHE.get(key)
    if hit is None:
        hit = (builtin_speed(twa, tws) if _LEARNED is None
               else min(MAX_SPEED, max(0.0, float(_LEARNED(twa, tws)))))
        _SPEED_CACHE[key] = hit
    return hit


def best_vmg_angle(tws: float, to_wind: bool = True) -> tuple[float, float]:
    """The angle that makes best progress dead upwind (or dead downwind), and its VMG."""
    best_a, best_v = None, -1.0
    lo, hi = (NO_GO, 100) if to_wind else (100, 180)
    a = lo
    while a <= hi:
        v = boat_speed(a, tws) * (math.cos(math.radians(a)) if to_wind
                                  else -math.cos(math.radians(a)))
        if v > best_v:
            best_a, best_v = a, v
        a += 1
    return best_a, best_v


# What a tack or a gybe costs, in hours of sailing lost. Wearing a full-rigged ship round
# is all hands on the braces for a good half hour, and she bleeds speed doing it. The
# exact figure matters less than that it is not zero: see isochrone_route.
TURN_COST_H = 0.5

# The engine is there, but off by default. Below engine_below_kn of true wind the router can
# let her motor at ENGINE_KN on any heading, or sail if that is faster. On 24 December 2026
# Christer said they mean to sail the whole way to Fernando de Noronha, light air or not,
# so the drawn course does the same: a calm is something she ghosts through under sail.
ENGINE_BELOW_KN = None
ENGINE_KN = 5.5


# ------------------------------------------------------------------ geometry
R_NM = 3440.065


def nm_between(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * R_NM * math.asin(math.sqrt(h))


def bearing(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlon = lon2 - lon1
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def step_from(pos: tuple[float, float], course: float, dist_nm: float) -> tuple[float, float]:
    lat1, lon1 = math.radians(pos[0]), math.radians(pos[1])
    d = dist_nm / R_NM
    c = math.radians(course)
    lat2 = math.asin(math.sin(lat1) * math.cos(d) + math.cos(lat1) * math.sin(d) * math.cos(c))
    lon2 = lon1 + math.atan2(math.sin(c) * math.sin(d) * math.cos(lat1),
                             math.cos(d) - math.sin(lat1) * math.sin(lat2))
    return (math.degrees(lat2), (math.degrees(lon2) + 540) % 360 - 180)


# ---------------------------------------------------------------- wind field


class WindField:
    """Wind on a coarse lat/lon/time lattice, with linear interpolation between nodes.

    One Open-Meteo call covers the whole box for the whole passage, so routing does not
    need a request per trial position - which is what would make this unaffordable.
    """

    def __init__(self, lats: list[float], lons: list[float], times: list[datetime],
                 speed: dict, direction: dict):
        self.lats, self.lons, self.times = lats, lons, times
        self.speed, self.direction = speed, direction

    @staticmethod
    def _span(lo: float, hi: float, step: float) -> list[float]:
        n = max(2, int(math.ceil((hi - lo) / step)) + 1)
        return [lo + (hi - lo) * i / (n - 1) for i in range(n)]

    @classmethod
    def fetch(cls, box: tuple[float, float, float, float], depart: datetime, hours: int,
              get_json, step_deg: float = 1.5, step_h: int = 3,
              max_nodes: int = 90) -> "WindField | None":
        """box is (lat_min, lat_max, lon_min, lon_max), padded by the caller."""
        lat_min, lat_max, lon_min, lon_max = box
        lats = cls._span(lat_min, lat_max, step_deg)
        lons = cls._span(lon_min, lon_max, step_deg)
        while len(lats) * len(lons) > max_nodes and step_deg < 12:
            step_deg *= 1.5
            lats = cls._span(lat_min, lat_max, step_deg)
            lons = cls._span(lon_min, lon_max, step_deg)

        nodes = [(la, lo) for la in lats for lo in lons]
        past_days = 0
        days = max(2, min(16, hours // 24 + 2))
        params = {
            "latitude": ",".join(f"{la:.3f}" for la, _ in nodes),
            "longitude": ",".join(f"{lo:.3f}" for _, lo in nodes),
            "hourly": "wind_speed_10m,wind_direction_10m",
            "wind_speed_unit": "kn",
            "forecast_days": str(days),
            "timezone": "UTC",
        }
        data = get_json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params),
                        timeout=60)
        if not data:
            return None
        blocks = data if isinstance(data, list) else [data]
        if len(blocks) < len(nodes):
            return None

        raw_times = (blocks[0].get("hourly") or {}).get("time") or []
        if not raw_times:
            return None
        stamps = [datetime.strptime(t, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
                  for t in raw_times]
        keep = [i for i, t in enumerate(stamps)
                if depart - timedelta(hours=step_h) <= t <= depart + timedelta(hours=hours + step_h)
                and t.hour % step_h == 0]
        if len(keep) < 2:
            keep = list(range(0, len(stamps), step_h))
        times = [stamps[i] for i in keep]

        speed: dict = {}
        direction: dict = {}
        for k, (la, lo) in enumerate(nodes):
            h = blocks[k].get("hourly") or {}
            ws, wd = h.get("wind_speed_10m") or [], h.get("wind_direction_10m") or []
            if not ws:
                return None
            speed[(round(la, 3), round(lo, 3))] = [ws[i] if i < len(ws) else None for i in keep]
            direction[(round(la, 3), round(lo, 3))] = [wd[i] if i < len(wd) else None for i in keep]
        return cls([round(x, 3) for x in lats], [round(x, 3) for x in lons],
                   times, speed, direction)

    def _bracket(self, values: list[float], v: float) -> tuple[int, int, float]:
        if v <= values[0]:
            return 0, 0, 0.0
        if v >= values[-1]:
            return len(values) - 1, len(values) - 1, 0.0
        for i in range(1, len(values)):
            if v <= values[i]:
                span = values[i] - values[i - 1]
                return i - 1, i, (0.0 if span == 0 else (v - values[i - 1]) / span)
        return len(values) - 1, len(values) - 1, 0.0

    def at(self, lat: float, lon: float, when: datetime) -> tuple[float, float]:
        """Wind speed in knots and direction in degrees (the way it comes FROM)."""
        i0, i1, fi = self._bracket(self.lats, lat)
        j0, j1, fj = self._bracket(self.lons, lon)
        k0, k1, fk = self._bracket([t.timestamp() for t in self.times], when.timestamp())

        def node(i, j, k):
            key = (self.lats[i], self.lons[j])
            s = (self.speed.get(key) or [None])[k] if k < len(self.speed.get(key) or []) else None
            d = (self.direction.get(key) or [None])[k] if k < len(self.direction.get(key) or []) else None
            return s, d

        # Average the eight surrounding nodes, with directions summed as vectors so that
        # 350 and 10 degrees average to 0 rather than to 180.
        sx = sy = ssum = wsum = 0.0
        for i, wi in ((i0, 1 - fi), (i1, fi if i1 != i0 else 0.0)):
            for j, wj in ((j0, 1 - fj), (j1, fj if j1 != j0 else 0.0)):
                for k, wk in ((k0, 1 - fk), (k1, fk if k1 != k0 else 0.0)):
                    w = wi * wj * wk
                    if w <= 0:
                        continue
                    s, d = node(i, j, k)
                    if s is None or d is None:
                        continue
                    r = math.radians(d)
                    sx += w * math.sin(r) * s
                    sy += w * math.cos(r) * s
                    ssum += w * s
                    wsum += w
        if wsum <= 0:
            return 0.0, 0.0
        speed = ssum / wsum
        if abs(sx) < 1e-9 and abs(sy) < 1e-9:
            return speed, 0.0
        return speed, (math.degrees(math.atan2(sx, sy)) + 360) % 360


class CurrentField(WindField):
    """Ocean current on the same lattice as a WindField, from Open-Meteo's marine model.

    at() gives speed in knots and the direction the water flows TOWARDS - the oceanographic
    convention, the opposite of wind. Near the equator this is the South Equatorial Current,
    setting west at half a knot to a knot and a half: a quarter of her speed in light air,
    and the reason a ship bound for Fernando de Noronha keeps her easting.
    """

    # What Open-Meteo may answer in, to knots.
    TO_KN = {"km/h": 1 / 1.852, "m/s": 3600 / 1852, "kn": 1.0, "mph": 1609.344 / 1852}

    @classmethod
    def fetch_like(cls, wind: WindField, depart: datetime, hours: int,
                   get_json) -> "CurrentField | None":
        nodes = [(la, lo) for la in wind.lats for lo in wind.lons]
        params = {
            "latitude": ",".join(f"{la:.3f}" for la, _ in nodes),
            "longitude": ",".join(f"{lo:.3f}" for _, lo in nodes),
            "hourly": "ocean_current_velocity,ocean_current_direction",
            "forecast_days": str(max(2, min(8, hours // 24 + 2))),
            "timezone": "UTC",
        }
        data = get_json("https://marine-api.open-meteo.com/v1/marine?"
                        + urllib.parse.urlencode(params), timeout=60)
        return cls.from_blocks(data, nodes, wind.lats, wind.lons, depart, hours)

    @classmethod
    def from_blocks(cls, data, nodes, lats, lons, depart: datetime, hours: int,
                    step_h: int = 3) -> "CurrentField | None":
        if not data:
            return None
        blocks = data if isinstance(data, list) else [data]
        if len(blocks) < len(nodes):
            return None
        unit = ((blocks[0].get("hourly_units") or {}).get("ocean_current_velocity") or "km/h")
        factor = cls.TO_KN.get(unit.strip())
        if factor is None:
            return None                       # an unknown unit is worse than no current
        raw_times = (blocks[0].get("hourly") or {}).get("time") or []
        if not raw_times:
            return None
        stamps = [datetime.strptime(t, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
                  for t in raw_times]
        keep = [i for i, t in enumerate(stamps)
                if depart - timedelta(hours=step_h) <= t <= depart + timedelta(hours=hours + step_h)
                and t.hour % step_h == 0]
        if len(keep) < 2:
            keep = list(range(0, len(stamps), step_h))
        speed: dict = {}
        direction: dict = {}
        any_water = False
        for k, (la, lo) in enumerate(nodes):
            h = blocks[k].get("hourly") or {}
            vs, ds = h.get("ocean_current_velocity") or [], h.get("ocean_current_direction") or []
            key = (round(la, 3), round(lo, 3))
            # Land, and ocean the model does not cover, come back as nulls; at() skips them.
            speed[key] = [vs[i] * factor if i < len(vs) and vs[i] is not None else None
                          for i in keep]
            direction[key] = [ds[i] if i < len(ds) else None for i in keep]
            any_water = any_water or any(v is not None for v in speed[key])
        if not any_water:
            return None
        return cls([round(x, 3) for x in lats], [round(x, 3) for x in lons],
                   [stamps[i] for i in keep], speed, direction)


class GridField:
    """The map's own wind grid (data/wind.json): fine, hourly, and only near her.

    The routing field is fetched for the whole passage and so is coarse - on the way to
    Fernando de Noronha its nodes were 2.25 degrees apart. Across the doldrums, where the
    north-east trade meets the south-east one inside a degree or two, that averaged the two
    into an easterly that blew nowhere, and the drawn line disagreed with the arrows drawn
    under it. This is the 9 x 9 grid those arrows come from, about 0.6 degrees apart.
    """

    def __init__(self, cells: list, times: list[datetime]):
        self.cells, self.times = cells, times
        self.lat_lo = min(c["lat"] for c in cells)
        self.lat_hi = max(c["lat"] for c in cells)
        self.lon_lo = min(c["lon"] for c in cells)
        self.lon_hi = max(c["lon"] for c in cells)
        gaps = [abs(a["lat"] - b["lat"]) + abs(a["lon"] - b["lon"])
                for a in cells[:12] for b in cells if a is not b]
        self.spacing = max(0.1, min((g for g in gaps if g > 0.05), default=0.6))
        self._stamps = [t.timestamp() for t in times]

    @classmethod
    def from_json(cls, grid: dict | None) -> "GridField | None":
        """wind.json as the job writes it: speeds in m/s, directions the wind comes FROM."""
        if not grid or not grid.get("cells") or not grid.get("times"):
            return None
        try:
            times = [datetime.strptime(t[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
                     for t in grid["times"]]
        except ValueError:
            return None
        cells = []
        for c in grid["cells"]:
            ws, wd = c.get("ws") or [], c.get("wd") or []
            if c.get("lat") is None or c.get("lon") is None or not ws:
                continue
            cells.append({"lat": float(c["lat"]), "lon": float(c["lon"]),
                          "ws": [None if v is None else v * 3600 / 1852 for v in ws],
                          "wd": wd})
        if len(cells) < 4 or len(times) < 2:
            return None
        return cls(cells, times)

    def weight(self, lat: float, lon: float, when: datetime) -> float:
        """How far to trust this grid here: 1 well inside it, easing to 0 at its edges and
        over its last six hours, so the route does not jump where it hands over."""
        edge = min(lat - self.lat_lo, self.lat_hi - lat, lon - self.lon_lo, self.lon_hi - lon)
        if edge <= 0:
            return 0.0
        w = min(1.0, edge / self.spacing)
        t = when.timestamp()
        if t < self._stamps[0] or t > self._stamps[-1]:
            return 0.0
        return w * min(1.0, (self._stamps[-1] - t) / (6 * 3600))

    def at(self, lat: float, lon: float, when: datetime) -> tuple[float, float]:
        t = when.timestamp()
        k1 = next((i for i, s in enumerate(self._stamps) if s >= t), len(self._stamps) - 1)
        k0 = max(0, k1 - 1)
        span = self._stamps[k1] - self._stamps[k0]
        fk = 0.0 if span <= 0 else min(1.0, max(0.0, (t - self._stamps[k0]) / span))
        reach = 1.5 * self.spacing
        sx = sy = ssum = wsum = 0.0
        for c in self.cells:
            d = math.hypot(c["lat"] - lat, c["lon"] - lon)
            if d > reach:
                continue
            wc = 1.0 / max(d, 0.01) ** 2
            for k, wk in ((k0, 1 - fk), (k1, fk)):
                if wk <= 0 or k >= len(c["ws"]) or k >= len(c["wd"]):
                    continue
                s, dr = c["ws"][k], c["wd"][k]
                if s is None or dr is None:
                    continue
                w = wc * wk
                r = math.radians(dr)
                sx += w * math.sin(r) * s
                sy += w * math.cos(r) * s
                ssum += w * s
                wsum += w
        if wsum <= 0:
            return 0.0, 0.0
        return ssum / wsum, (math.degrees(math.atan2(sx, sy)) + 360) % 360


class BlendedField:
    """The fine grid where it reaches, the coarse field everywhere else, eased between."""

    def __init__(self, coarse, fine: GridField):
        self.coarse, self.fine = coarse, fine

    def at(self, lat: float, lon: float, when: datetime) -> tuple[float, float]:
        w = self.fine.weight(lat, lon, when)
        if w <= 0:
            return self.coarse.at(lat, lon, when)
        fs, fd = self.fine.at(lat, lon, when)
        if w >= 1 and fs > 0:
            return fs, fd
        cs, cd = self.coarse.at(lat, lon, when)
        if fs <= 0:
            return cs, cd
        x = w * fs * math.sin(math.radians(fd)) + (1 - w) * cs * math.sin(math.radians(cd))
        y = w * fs * math.cos(math.radians(fd)) + (1 - w) * cs * math.cos(math.radians(cd))
        return w * fs + (1 - w) * cs, (math.degrees(math.atan2(x, y)) + 360) % 360


# ----------------------------------------------------------------- the router


def leg_clear(a, b, is_sea, free_from=None, free_nm=6.0, sample_nm=2.0) -> bool:
    """True when the WHOLE leg is water, not merely the point it ends on.

    The search used to test the endpoint alone. Over open ocean that is the same question;
    coming at Shetland from the west it is not. A three-hour step at eight knots is
    twenty-four miles and Shetland is about fifteen miles across, so the search could put
    one node in the Atlantic, the next in the North Sea, and sail her over Lerwick in
    between - with both ends legitimately at sea. It did exactly that: a course drawn from
    forty miles west crossed the mainland twice.

    free_from is her actual position. The sea mask keeps six kilometres clear of land, so a
    ship in or near a harbour sits inside it; samples that close to where she really is are
    ignored, or nothing could ever leave port.
    """
    if not is_sea:
        return True
    d = nm_between(a, b)
    if d <= 0:
        return True
    n = max(2, int(d / sample_nm) + 1)
    brg = bearing(a, b)
    for i in range(1, n + 1):
        p = step_from(a, brg, d * i / n)
        if is_sea(p[0], p[1]):
            continue
        if free_from and nm_between(p, free_from) <= free_nm:
            continue
        return False
    return True


def _nearest_on_leg(a, b, goal, sample_nm=0.5):
    """The point of the leg a->b nearest goal, and how far along the leg it is (0..1)."""
    d = nm_between(a, b)
    if d <= 0:
        return b, 1.0
    n = max(1, int(d / sample_nm))
    brg = bearing(a, b)
    best, best_f, best_d = b, 1.0, nm_between(b, goal)
    for i in range(1, n):
        p = step_from(a, brg, d * i / n)
        dd = nm_between(p, goal)
        if dd < best_d - 1e-9:
            best, best_f, best_d = p, i / n, dd
    return best, best_f


def isochrone_route(start: tuple[float, float], goal: tuple[float, float],
                    depart: datetime, field: WindField,
                    is_sea=None, step_h: float = 3.0, max_hours: float = 240.0,
                    headings: int = 36, sectors: int = 90,
                    arrive_within_nm: float = 12.0,
                    approach: list | None = None,
                    course_now: float | None = None,
                    turn_cost_h: float = TURN_COST_H,
                    current: "CurrentField | None" = None,
                    engine_below_kn: float | None = ENGINE_BELOW_KN,
                    engine_kn: float = ENGINE_KN):
    """The fastest sailing route from start to goal, or None if she cannot get there.

    course_now is the course she is steering now, if known. Every tack or gybe costs
    turn_cost_h hours of sailing, and that includes one at the very start, from the side
    she is on now. Without that the router had no reason to prefer one order of legs over
    another: on 20 December 2026, running south at 181° with the trade wind from 52°, it
    drew her wearing round at once onto 260° and back onto 200° six hours later - two
    manoeuvres a full-rigged ship would never make, when holding on and wearing once later
    gets to the same place.

    current, if given, sets her along with the water: the speed from the polar is through
    the water, and the step over the ground adds the drift. engine_below_kn lets her motor
    at engine_kn in light air (None to never motor); a leg under engine is no tack or gybe.

    Returns {"points": [{lat, lon, t, twa, tws, sog, course}], "hours": float,
             "tacks": [indices into points]}
    """
    # Open water between a position and the goal. A goal that is itself inside the land
    # mask - a quay, which the mask's six-kilometre clearance swallows - would fail that
    # for every position there is, and the search would never arrive: on 28 December 2026
    # it wandered up and down off Fernando de Noronha for two days of forecast. So the
    # mask's own clearance round such a goal does not count.
    goal_free_nm = 0.0 if (not is_sea or is_sea(goal[0], goal[1])) else 6.0

    def clear_to_goal(pos):
        return leg_clear(pos, goal, is_sea, free_from=goal, free_nm=goal_free_nm)

    if nm_between(start, goal) <= arrive_within_nm and clear_to_goal(start):
        # Already there - but the run in still has to be drawn, or a ship ten miles off
        # gets a course that is one point long.
        node = {"lat": start[0], "lon": start[1], "h": 0.0, "parent": None,
                "course": None, "tws": None, "twa": None, "sog": None}
        return _unwind([node], 0, depart, goal, approach)

    # frontier entries: (lat, lon, hours, parent index, course steered, tws, twa, sog)
    # The start carries the side she has the wind on now, so that leaving it is a
    # manoeuvre like any other. Its twa is kept out of the output (see _unwind).
    side0 = None
    if course_now is not None:
        tws0, wdir0 = field.at(start[0], start[1], depart)
        if tws0 > 0:
            side0 = ((course_now - wdir0 + 180) % 360) - 180
    nodes = [{"lat": start[0], "lon": start[1], "h": 0.0, "parent": None,
              "course": None, "tws": None, "twa": None, "sog": None, "side": side0}]
    frontier = [0]
    steps = int(max_hours / step_h)

    for _ in range(steps):
        candidates = []
        for idx in frontier:
            n = nodes[idx]
            when = depart + timedelta(hours=n["h"])
            tws, wdir = field.at(n["lat"], n["lon"], when)
            calm = engine_below_kn is not None and tws < engine_below_kn
            if tws <= 0 and not calm:
                continue
            cur_kn, cur_to = current.at(n["lat"], n["lon"], when) if current else (0.0, 0.0)
            for hi in range(headings):
                course = hi * (360.0 / headings)
                twa = ((course - wdir + 180) % 360) - 180
                stw = boat_speed(twa, tws) if tws > 0 else 0.0
                engine = calm and engine_kn > stw
                if engine:
                    stw = engine_kn
                if stw <= 0.05:
                    continue
                was = n["twa"] if n["twa"] is not None else n.get("side")
                turned = (not engine and not n.get("engine") and was is not None
                          and was * twa < 0 and abs(was) + abs(twa) > 40)
                dist = stw * max(0.0, step_h - (turn_cost_h if turned else 0.0))
                if dist <= 0:
                    continue
                pos = step_from((n["lat"], n["lon"]), course, dist)
                if cur_kn > 0.05:
                    pos = step_from(pos, cur_to, cur_kn * step_h)
                sog = nm_between((n["lat"], n["lon"]), pos) / step_h
                # The endpoint first, because it is one lookup and rejects most of them,
                # then the water in between - see leg_clear.
                if is_sea and not is_sea(pos[0], pos[1]):
                    continue
                if not leg_clear((n["lat"], n["lon"]), pos, is_sea, free_from=start):
                    continue
                candidates.append((pos, n["h"] + step_h, idx, course, tws, twa, sog,
                                   engine, stw))

        if not candidates:
            break

        # Keep the position that has got furthest towards the goal in each bearing sector,
        # measured from the start. This is what stops the fan exploding.
        best: dict[int, tuple] = {}
        for cand in candidates:
            pos = cand[0]
            sector = int(bearing(start, pos) / (360.0 / sectors)) % sectors
            gain = nm_between(start, goal) - nm_between(pos, goal)
            prev = best.get(sector)
            if prev is None or gain > prev[0]:
                best[sector] = (gain, cand)

        frontier = []
        arrived, arrived_eta = None, None
        for _, cand in best.values():
            pos, hours, parent, course, tws, twa, sog, engine, stw = cand
            nodes.append({"lat": pos[0], "lon": pos[1], "h": hours, "parent": parent,
                          "course": course, "tws": tws, "twa": twa, "sog": sog,
                          "engine": engine, "stw": stw})
            here = len(nodes) - 1
            frontier.append(here)
            # Near enough AND with open water between her and the goal. Without the second
            # test "arrived" meant within twelve miles in any direction, and on 27 December
            # 2026 she was arriving south-east of Fernando de Noronha with the anchorage on
            # the north side: the run in from there was drawn straight over the island.
            #
            # And at the point of the leg nearest the goal, not at its end. A three-hour leg
            # is twenty miles: on 28 December 2026 she was fifteen miles off and the course
            # sailed seven miles past the sea entrance before turning back to it.
            pn = nodes[parent]
            near, frac = _nearest_on_leg((pn["lat"], pn["lon"]), pos, goal)
            if nm_between(near, goal) <= arrive_within_nm and clear_to_goal(near):
                h_near = pn["h"] + frac * (hours - pn["h"])
                # Judged by when she would be AT the goal, the rest at this leg's speed -
                # not by when she first comes within twelve miles of it, which rewarded a
                # short leg the wrong way that just happened to cross the circle soonest.
                eta = h_near + nm_between(near, goal) / max(sog or 6.0, 1.0)
                if arrived is None or eta < arrived_eta:
                    arrived_eta = eta
                    if frac < 1.0:
                        nodes.append(dict(nodes[here], lat=near[0], lon=near[1], h=h_near))
                        arrived = len(nodes) - 1
                    else:
                        arrived = here

        if arrived is not None:
            return _unwind(nodes, arrived, depart, goal, approach)

    # Never reached it: give back the best effort so the page can still draw something.
    if not frontier:
        return None
    closest = min(frontier, key=lambda i: nm_between((nodes[i]["lat"], nodes[i]["lon"]), goal))
    out = _unwind(nodes, closest, depart, goal, approach)
    out["reached"] = False
    return out


def _unwind(nodes: list, end: int, depart: datetime, goal: tuple,
            approach: list | None = None) -> dict:
    chain = []
    i = end
    while i is not None:
        chain.append(nodes[i])
        i = nodes[i]["parent"]
    chain.reverse()

    points = []
    for n in chain:
        points.append({
            "lat": round(n["lat"], 4), "lon": round(n["lon"], 4),
            "t": (depart + timedelta(hours=n["h"])).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "hours": round(n["h"], 1),
            "course": None if n["course"] is None else round(n["course"]),
            "twa": None if n["twa"] is None else round(n["twa"]),
            "tws": None if n["tws"] is None else round(n["tws"], 1),
            "sog": None if n["sog"] is None else round(n["sog"], 1),
        })
        if n.get("engine"):
            points[-1]["engine"] = True

    # ...and then the run in.
    #
    # The search stops as soon as it is within arrive_within_nm of the port, because an
    # isochrone steps in whole hours and can never land exactly on a quay. That left the
    # drawn course ending twelve miles offshore, reading as a route that gave up short of
    # where she was going.
    #
    # Appending the port on its own was not enough, and the map said so immediately: Lerwick
    # sits on the WEST side of Bressay, so a straight line to it from the east goes over the
    # island. The approach has to go round. It is not ours to compute either - the sea mask
    # this project routes on keeps six kilometres clear of land, and Lerwick Sound is about
    # one kilometre wide, so no cell inside it is navigable as far as the grid is concerned.
    #
    # So the run in follows the port's OWN approach waypoints out of ports.json, which is
    # where somebody already worked out which side of the island to pass. It carries no wind
    # angle, no tack and no speed, and is flagged so nothing downstream mistakes it for
    # something the router chose: in a real ship these last miles are pilotage, and never
    # were ours to plan.
    #
    # The caller also aims the SEARCH at the first of those waypoints rather than at the
    # quay. That matters more than it looks: "arrived" here means within twelve miles of the
    # goal, in any direction, so a search aimed at the berth can finish north-west of the
    # island and then have to cross it to reach an approach point that lies east. Aimed at
    # the sea entrance instead, it arrives from seaward, which is the only way a ship can.
    if points:
        run_in = list(approach) if approach else [goal]
        last = points[-1]
        for leg in run_in:
            gap = nm_between((last["lat"], last["lon"]), leg)
            if gap < 0.3:
                continue
            speed = last["sog"] or 6.0
            hours = last["hours"] + gap / max(speed, 1.0)
            last = {
                "lat": round(leg[0], 4), "lon": round(leg[1], 4),
                "t": (depart + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "hours": round(hours, 1),
                "course": None, "twa": None, "tws": None, "sog": None,
                "final": True,
            }
            points.append(last)

    # A tack or a gybe: the wind crosses from one side to the other.
    tacks = []
    for k in range(2, len(points)):
        a, b = points[k - 1]["twa"], points[k]["twa"]
        if a is None or b is None or points[k - 1].get("engine") or points[k].get("engine"):
            continue
        if a * b < 0 and abs(a) + abs(b) > 40:
            tacks.append(k)

    return {"points": points, "hours": round(points[-1]["hours"], 1), "tacks": tacks,
            "reached": True}
