"""The time zones ashore: borders where clocks differ, and the time there on a tap.

Asked for on 27 December 2026: a parent needs the time in the country the children ring from.
The file carries only zone names; the page reads offset and summer time from the browser.
Nothing leaves the machine.
"""
import http.server
import json
import re
import socketserver
import sys
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mapopen import open_map  # noqa: E402

LOCAL = ("http://127.0.0.1", "http://localhost")
ROOT = Path(__file__).resolve().parent.parent
fails = []


def check(label, ok, detail=""):
    if not ok:
        fails.append(f"{label} {detail}".strip())


data = json.loads((ROOT / "data" / "landzones.json").read_text())
check("there are borders", len(data["borders"]) > 10)
check("there are zones", len(data["areas"]) > 5)
check("no offsets are stored, only zone names",
      all(set(a) == {"tz", "rings"} for a in data["areas"]))
check("each port's tooltip carries its local time",
      "Local time ${portClock(q.tz)}" in (ROOT / "index.html").read_text())
check("the file is small enough for a phone",
      (ROOT / "data" / "landzones.json").stat().st_size < 120_000)


class Quiet(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(ROOT), **k)

    def log_message(self, *a):
        pass


socketserver.TCPServer.allow_reuse_address = True
httpd = socketserver.TCPServer(("127.0.0.1", 0), Quiet)
PORT = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()

with sync_playwright() as pw:
    b = pw.chromium.launch(args=["--no-sandbox"])
    pg = b.new_page(viewport={"width": 430, "height": 900})
    open_map(pg)
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(LOCAL) else r.abort())
    pg.goto(f"http://127.0.0.1:{PORT}/index.html", wait_until="load")
    pg.wait_for_timeout(2500)
    check("the borders are on the map", pg.evaluate("() => !!landZones.borders && map.hasLayer(landZones.borders)"))
    # No clocks standing on the map: on 27 December they ended up out on the water.
    pg.evaluate("() => { map.setView([52, 0], 5, { animate: false }); }")
    pg.wait_for_timeout(300)
    check("no clocks standing on the map",
          pg.evaluate("() => document.querySelectorAll('.land-zone, .port-clock').length") == 0)
    # Each port lies in its own zone, by the zone file - so a tap there gives its clock.
    plan = json.loads((ROOT / "data" / "ports.json").read_text())["ports"]
    for q in plan:
        got = pg.evaluate("([a, b]) => landZoneAt(a, b)", [q["lat"], q["lon"]])
        same = pg.evaluate("([a, b]) => landClock(a) === landClock(b)", [got or "UTC", q["tz"]]) if got else False
        check(f"{q['name']} is in a zone with its own clock", same, f"(zone {got}, port {q['tz']})")
    # London and Paris an hour apart, whatever the season.
    lon = pg.evaluate("() => landClock('Europe/London')")
    par = pg.evaluate("() => landClock('Europe/Paris')")
    off = lambda t: float(re.search(r"UTC([+−])(\d+)", t).group(2)) * (-1 if "−" in t else 1)
    check("London and Paris are an hour apart", off(par) - off(lon) == 1, f"({lon} / {par})")
    # A tap on land brings the time there up in the tip.
    pg.evaluate("() => { map.setView([50.5, 3.0], 7, { animate: false }); }")
    pg.wait_for_timeout(300)
    box = pg.locator("#map").bounding_box()
    pg.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    pg.wait_for_timeout(200)
    tip = pg.evaluate("() => { const t = document.querySelector('.glyphtip, #glyphtip');"
                      " return t ? t.innerText : ''; }")
    check("a tap on land shows the local time", re.search(r"Local time \d\d:\d\d \(UTC\+1\)", tip),
          f"({tip!r})")
    check("no script errors", not errs, f"({errs[:2]})")
    b.close()

httpd.shutdown()
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
