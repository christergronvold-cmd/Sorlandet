#!/usr/bin/env python3
"""Build data/landzones.json: the time zones ASHORE along the voyage, small enough for a phone.

Asked for on 27 December 2026. The map already draws the nautical zones at sea, fifteen
degrees each; ashore the clock follows borders and summer time, which is what a parent needs
when the children ring from port.

Source: timezone-boundary-builder's "timezones-now" release (built from OpenStreetMap),
https://github.com/evansiroky/timezone-boundary-builder/releases - the variant in which zones
that keep the same clock today and in future are merged, so Oslo, Stockholm and Berlin are one
zone and no border is drawn between countries whose clocks agree. Run by hand when the plan
gains new waters:

    curl -LO https://github.com/evansiroky/timezone-boundary-builder/releases/latest/download/timezones-now.geojson.zip
    unzip timezones-now.geojson.zip
    python3 scripts/build_landzones.py combined-now.json

Needs shapely (pip install shapely); the job itself does not use this script.

Only the zone NAMES go to the page, never an offset: the browser reads the offset out of the
zone name itself, which is what carries summer time. What is drawn:
  borders - only the lines where two zones meet, not the coasts (the map has those already)
  zones   - one label point per sizeable piece of each zone near the route
"""
import json
import sys
from pathlib import Path

from shapely.geometry import shape, box, Point, LineString, MultiLineString
from shapely.ops import unary_union, linemerge

ROOT = Path(__file__).resolve().parent.parent
REACH_DEG = 9.0          # how far either side of the plan a zone is kept
SIMPLIFY_DEG = 0.02      # about a kilometre; borders are drawn at country scale
MIN_LABEL_AREA = 0.15    # square degrees; smaller pieces get a label only if a port is in them


def region():
    plan = json.loads((ROOT / "data" / "ports.json").read_text())
    pts = []
    for q in plan["ports"]:
        pts.append((q["lon"], q["lat"]))
        pts += [(w[1], w[0]) for w in q.get("waypoints") or []]
    line = LineString(pts)
    ports = [(q["name"], Point(q["lon"], q["lat"])) for q in plan["ports"]]
    return line.buffer(REACH_DEG), ports


def lines_of(geom):
    if geom.is_empty:
        return []
    if geom.geom_type == "LineString":
        return [geom]
    if geom.geom_type == "MultiLineString":
        return list(geom.geoms)
    if hasattr(geom, "geoms"):
        out = []
        for g in geom.geoms:
            out += lines_of(g)
        return out
    return []


def main(src):
    area, ports = region()
    data = json.loads(Path(src).read_text())
    zones = []
    for f in data["features"]:
        g = shape(f["geometry"])
        if not g.intersects(area):
            continue
        g = g.intersection(area).buffer(0)
        if g.is_empty:
            continue
        zones.append((f["properties"]["tzid"], g))
    print(f"{len(zones)} zones near the route")

    # Borders: where two zones touch. Each pair once.
    borders = []
    for i, (ta, a) in enumerate(zones):
        for tb, b in zones[i + 1:]:
            if not a.envelope.intersects(b.envelope):
                continue
            shared = a.boundary.intersection(b.boundary)
            for ln in lines_of(shared):
                if ln.length > 0.01:
                    borders.append(ln)
    merged = unary_union(borders) if borders else MultiLineString()
    merged = linemerge(lines_of(merged)).simplify(SIMPLIFY_DEG)
    out_borders = []
    for ln in lines_of(merged):
        coords = [[round(y, 3), round(x, 3)] for x, y in ln.coords]
        if len(coords) >= 2:
            out_borders.append(coords)

    # Labels: a point inside each sizeable piece, plus every piece a port lies in.
    labels = []
    for tz, g in zones:
        parts = list(g.geoms) if hasattr(g, "geoms") else [g]
        for part in parts:
            port = next((n for n, p in ports if part.buffer(0.1).contains(p)), None)
            if part.area < MIN_LABEL_AREA and not port:
                continue
            at = part.representative_point()
            labels.append({"tz": tz, "at": [round(at.y, 2), round(at.x, 2)],
                           "area": round(part.area, 2), **({"port": port} if port else {})})

    out = {"source": "timezone-boundary-builder, timezones-now (OpenStreetMap)",
           "zones": labels, "borders": out_borders}
    path = ROOT / "data" / "landzones.json"
    path.write_text(json.dumps(out, separators=(",", ":")))
    print(f"{len(labels)} labels, {len(out_borders)} border lines, "
          f"{sum(len(b) for b in out_borders)} points, {path.stat().st_size / 1024:.0f} KB")


if __name__ == "__main__":
    main(sys.argv[1])
