"""Wind and rain as colour on the map, along her wake and her way to the next port.

29 December 2026: "Kan vi få opp en type heatmap over vind på kartet? som beveger seg med
slider vi har med tid? Vind og regn kanskje?", then the belt along the route to Suriname,
then two days back for the readers who come in the morning and want to see how the night
went. The Ships button went the same day, and Wind colour and Rain sit after Wind and
Weather.

Checks the belt the job builds (scripts/routewx.py) without the network, and the page
with a fixed copy of the data: the buttons, that the belt is only fetched when somebody
asks for colour, that it paints rain far outside the map's own grid, that wind and rain
take turns, and that an hour two days back still has colour.
"""
import http.server
import json
import math
import shutil
import socketserver
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from mapopen import open_map                                         # noqa: E402
import routewx as R                                                  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ("http://127.0.0.1", "http://localhost")
fails = []


def check(label, got, want):
    if got != want:
        fails.append(f"{label}: got {got!r}, wanted {want!r}")


# ---- 1. the belt ----------------------------------------------------------------------
NORONHA, PARAMARIBO = (-3.83, -32.41), (5.82, -55.155)
pts = R.belt([NORONHA, PARAMARIBO])
check("belt to Suriname is a few hundred points", 200 <= len(pts) <= 500, True)
far = max(min(R._seg_nm(R._xy(a, b, 1.0), R._xy(*NORONHA, 1.0), R._xy(*PARAMARIBO, 1.0))
              for _ in [0]) for a, b in pts)
check("no point further than the half width", far <= R.BELT_HALF_NM + 1, True)
check("same sea, same points", pts == R.belt([NORONHA, PARAMARIBO]), True)
check("a longer wake keeps the points it had", set(pts) <= set(R.belt([(-2.0, -31.0), NORONHA, PARAMARIBO])), True)

NOW = datetime(2026, 12, 29, 14, 20, tzinfo=timezone.utc)
ax = R.axis(NOW)
check("three-hourly", {(datetime.fromisoformat(b) - datetime.fromisoformat(a)).seconds for a, b in zip(ax, ax[1:])}, {10800})
check("two days back", ax[0], "2026-12-27T12:00")
check("six days ahead", ax[-1] >= "2027-01-04T12:00", True)

asked = []


def fake_get(url):
    asked.append(url)
    import urllib.parse
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    n = len(q["latitude"][0].split(","))
    hours = [(datetime(2026, 12, 26) + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in range(24 * 10)]
    return [{"hourly": {"time": hours, "wind_speed_10m": [7.04] * len(hours),
                        "precipitation": [0.36] * len(hours)}} for _ in range(n)]


new = R.refresh([NORONHA, PARAMARIBO], "Paramaribo", NOW, None, fake_get)
check("fetched in chunks", len(asked), math.ceil(len(pts) / R.CHUNK))
check("every point written", len(new["cells"]), len(pts))
check("values on the axis", (new["cells"][0]["ws"][0], new["cells"][0]["pr"][-1]), (7.0, 0.4))
check("both kept per point", sorted(new["cells"][0]), ["lat", "lon", "pr", "ws"])
asked.clear()
check("kept for six hours", R.refresh([NORONHA, PARAMARIBO], "Paramaribo", NOW + timedelta(hours=5), new, fake_get), None)
check("no call while kept", asked, [])
check("fetched at once for a new port",
      R.refresh([PARAMARIBO, (13.1, -59.63)], "Bridgetown", NOW + timedelta(hours=1), new, fake_get) is not None, True)
check("a failed fetch keeps the old file", R.refresh([NORONHA, PARAMARIBO], "Paramaribo",
                                                     NOW + timedelta(hours=7), new, lambda u: None), None)
src = (ROOT / "scripts" / "update.py").read_text()
check("the job builds it", "build_routewx(lat, lon, points)" in src, True)
check("the map grid carries rain", '"pr": _series(h.get("precipitation")' in src, True)

# ---- 2. the page --------------------------------------------------------------------
site = Path(tempfile.mkdtemp()) / "site"
shutil.copytree(ROOT, site, ignore=shutil.ignore_patterns(".git", "tests", "scripts", "__pycache__"))
latest = json.loads((site / "data" / "latest.json").read_text())
plat, plon = latest["position"]["lat"], latest["position"]["lon"]
now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
hours = [(now + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in range(-48, 73)]


def local(with_rain):
    cells = []
    for i in range(9):
        for j in range(9):
            c = {"lat": round(plat - 2 + i * 0.5, 3), "lon": round(plon - 2 + j * 0.5, 3),
                 "ws": [6.0] * len(hours), "wd": [90] * len(hours), "wc": [1] * len(hours),
                 "t2": [27] * len(hours)}
            if with_rain:
                c["pr"] = [0.0] * len(hours)
            cells.append(c)
    return {"generated_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "times": hours, "step_hours": 1,
            "cells": cells, "source": "open-meteo", "centre": [plat, plon]}


# The belt: rain only far to the west of her, well outside the map's own grid.
rtimes = R.axis(now)
rcells = []
for i in range(-12, 13):
    for j in range(-24, 3):
        lat, lon = round(plat + i * 0.667, 3), round(plon + j * 0.667, 3)
        rcells.append({"lat": lat, "lon": lon, "ws": [5.0] * len(rtimes),
                       "pr": [8.0 if lon < plon - 10 else 0.0] * len(rtimes)})
(site / "data" / "routewx.json").write_text(json.dumps(
    {"generated_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "key": "X", "step_hours": 3,
     "times": rtimes, "cells": rcells}))
WET = (plat, plon - 13)


def serve(folder):
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(folder), **k)

        def log_message(self, *a):
            pass
    httpd = socketserver.TCPServer(("127.0.0.1", 0), Quiet)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


PIXEL = """([lat, lon]) => {
    const c = document.querySelector('.glyph-canvas'); if (!c) return -1;
    const p = map.latLngToContainerPoint([lat, lon]);
    const k = c.width / c.clientWidth;
    return c.getContext('2d').getImageData(Math.round(p.x * k), Math.round(p.y * k), 1, 1).data[3];
}"""

errors = []
httpd = serve(site)
URL = f"http://127.0.0.1:{httpd.server_address[1]}/index.html"
with sync_playwright() as pw:
    br = pw.chromium.launch(args=["--no-sandbox"])
    for with_rain in (False, True):
        (site / "data" / "wind.json").write_text(json.dumps(local(with_rain)))
        pg = br.new_page(viewport={"width": 1300, "height": 1000})
        open_map(pg, site)
        pg.on("pageerror", lambda e: errors.append(str(e)))
        got = []
        pg.on("request", lambda r: got.append(r.url) if "routewx" in r.url else None)
        pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(LOCAL) else r.abort())
        pg.goto(URL, wait_until="load")
        pg.wait_for_timeout(2500)
        ids = pg.evaluate("""() => [...document.querySelectorAll('#windbar button')]
            .filter(b => b.id.endsWith('toggle')).map(b => b.id)""")
        check("buttons in order", ids, ["windtoggle", "windheattoggle", "wavetoggle", "weathertoggle",
                                         "raintoggle", "sattoggle"])
        check(f"Rain button with rain in the grid = {with_rain}",
              pg.is_visible("#raintoggle"), with_rain)
        if not with_rain:
            pg.close()
            continue
        check("the belt is not fetched before anyone asks", got, [])
        pg.evaluate(f"() => {{ map.setView([{plat}, {plon - 7}], 5); }}")
        pg.wait_for_timeout(500)
        check("nothing painted before", pg.evaluate(PIXEL, list(WET)), 0)
        pg.click("#raintoggle")
        pg.wait_for_timeout(1500)
        check("the belt fetched on asking", len(got), 1)
        check("rain painted far outside the map grid", pg.evaluate(PIXEL, list(WET)) > 100, True)
        check("dry sea left clear", pg.evaluate(PIXEL, [plat, plon - 3]), 0)
        key = pg.evaluate("() => { const k = document.getElementById('heatkey'); return k && !k.hidden ? k.innerText : ''; }")
        check("key for rain", "Rain" in key and "mm/h" in key, True)
        # Forty hours back: still colour.
        pg.evaluate("() => { const s = document.getElementById('windtime'); s.value = 8; s.dispatchEvent(new Event('input')); }")
        pg.wait_for_timeout(600)
        check("rain two days back", pg.evaluate(PIXEL, list(WET)) > 100, True)
        # Wind colour takes over from rain.
        pg.click("#windheattoggle")
        pg.wait_for_timeout(600)
        check("rain off when wind colour goes on", pg.evaluate("() => show.rain"), False)
        check("rain button says so", pg.inner_text("#raintoggle"), "Rain")
        check("wind painted where it is dry", pg.evaluate(PIXEL, [plat, plon - 3]) > 60, True)
        pg.click("#windheattoggle")
        pg.wait_for_timeout(400)
        check("all off, nothing painted", pg.evaluate(PIXEL, list(WET)), 0)
        check("key gone", pg.evaluate("() => document.getElementById('heatkey').hidden"), True)
        speed = pg.evaluate("""() => { const t = performance.now();
            show.rain = true; for (let k = 0; k < 5; k++) drawGrids(); show.rain = false;
            return (performance.now() - t) / 5; }""")
        if speed > 150:
            fails.append(f"one redraw of the rain takes {speed:.0f} ms")
        check("no Ships button", pg.locator("#shipstoggle").count(), 0)
        pg.close()
    br.close()
httpd.shutdown()
shutil.rmtree(site.parent, ignore_errors=True)

if errors:
    fails.append(f"the page threw: {errors[0][:200]}")
if fails:
    print("FAILURES")
    for f in fails:
        print(" -", f)
else:
    print("ALL CHECKS PASSED")
