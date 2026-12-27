"""The time zones ashore: borders where clocks differ, and each zone's own time.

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

LOCAL = ("http://127.0.0.1", "http://localhost")
ROOT = Path(__file__).resolve().parent.parent
fails = []


def check(label, ok, detail=""):
    if not ok:
        fails.append(f"{label} {detail}".strip())


data = json.loads((ROOT / "data" / "landzones.json").read_text())
check("there are borders", len(data["borders"]) > 10)
check("there are zones", len(data["zones"]) > 5)
check("no offsets are stored, only zone names",
      all(set(z) <= {"tz", "at", "area", "port"} for z in data["zones"]))
ports = {q["name"] for q in json.loads((ROOT / "data" / "ports.json").read_text())["ports"]}
named = {z.get("port") for z in data["zones"] if z.get("port")}
check("most ports lie in a labelled zone", len(named) >= len(ports) // 2, f"({sorted(named)})")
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
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(LOCAL) else r.abort())
    pg.goto(f"http://127.0.0.1:{PORT}/index.html", wait_until="load")
    pg.wait_for_timeout(2500)
    check("the borders are on the map", pg.evaluate("() => !!landZones.borders && map.hasLayer(landZones.borders)"))
    # Western Europe at zoom 5: Britain and the continent each show their own clock.
    pg.evaluate("() => { map.setView([52, 0], 5, { animate: false }); }")
    pg.wait_for_timeout(500)
    texts = pg.evaluate("() => [...document.querySelectorAll('.land-zone')].map(e => e.innerText)")
    check("clocks ashore are shown", len(texts) >= 2, f"({texts})")
    check("each reads UTC offset and time", all(re.match(r"UTC[+−]\d+(:30)? · \d\d:\d\d$", t) for t in texts),
          f"({texts})")
    # The offset is the zone's own today: London and Paris an hour apart, whatever the season.
    lon = pg.evaluate("() => landZoneText('Europe/London')")
    par = pg.evaluate("() => landZoneText('Europe/Paris')")
    off = lambda t: float(re.search(r"UTC([+−])(\d+)", t).group(2)) * (-1 if "−" in t else 1)
    check("London and Paris are an hour apart", off(par) - off(lon) == 1, f"({lon} / {par})")
    # Zoomed right out, no clocks: they would be a cloud of labels over the ocean.
    pg.evaluate("() => { map.setView([30, -30], 3, { animate: false }); }")
    pg.wait_for_timeout(300)
    check("none when zoomed right out", pg.evaluate("() => document.querySelectorAll('.land-zone').length") == 0)
    check("no script errors", not errs, f"({errs[:2]})")
    b.close()

httpd.shutdown()
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
