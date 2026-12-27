"""The expected course stops at the port; it does not walk on past it onto the next leg.

27 December 2026: the 168-hour mark stood beyond Fernando de Noronha, on the way to
Paramaribo, because the forecast ladder runs on through her days in port and out onto the
next leg. The cards may; the map and the slider stop at the quay. Nothing leaves the machine.
"""
import http.server
import json
import socketserver
import sys
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

LOCAL = ("http://127.0.0.1", "http://localhost")
ROOT = Path(__file__).resolve().parent.parent
SRC = (ROOT / "index.html").read_text()
fails = []


def check(label, ok, detail=""):
    if not ok:
        fails.append(f"{label} {detail}".strip())


# 27 December 2026: 171 nm in the voyage plan, 191 nm in "On the way to". One distance only,
# along the expected course: every place that says how far is left asks runAlongCourse.
check("one distance: the plan card, the tile and the way-to card share runAlongCourse",
      SRC.count("runAlongCourse()") >= 6 and "nm straight line" not in SRC
      and "Math.round(ahead.distance_nm)" not in SRC)
check("the map draws only the points on the way there",
      '.filter(pt => !pt.where || pt.where === "sea")' in SRC)


class Quiet(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(ROOT), **k)

    def log_message(self, *a):
        pass


socketserver.TCPServer.allow_reuse_address = True
httpd = socketserver.TCPServer(("127.0.0.1", 0), Quiet)
PORT = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()

PORT_AT = [-3.835, -32.41]
AHEAD = [
    {"hours": 24, "lat": -3.0, "lon": -31.7, "where": "sea"},
    {"hours": 48, "lat": PORT_AT[0], "lon": PORT_AT[1], "where": "port", "port": "Fernando de Noronha"},
    {"hours": 144, "lat": -3.83, "lon": -32.42, "where": "onward", "port": "Paramaribo"},
    {"hours": 168, "lat": -2.97, "lon": -34.44, "where": "onward", "port": "Paramaribo"},
]

with sync_playwright() as pw:
    b = pw.chromium.launch(args=["--no-sandbox"])
    pg = b.new_page(viewport={"width": 430, "height": 900})
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(LOCAL) else r.abort())
    pg.goto(f"http://127.0.0.1:{PORT}/index.html", wait_until="load")
    pg.wait_for_timeout(1500)
    pg.evaluate("a => { window.__ahead = { points: a }; }", AHEAD)
    late = pg.evaluate("() => aheadAt(168)")
    check("the slider holds her at the port", late and abs(late["lat"] - PORT_AT[0]) < 0.01
          and abs(late["lon"] - PORT_AT[1]) < 0.01, f"({late})")
    mid = pg.evaluate("() => aheadAt(36)")
    check("on the way there it still interpolates", mid and -3.84 < mid["lat"] < -3.0, f"({mid})")
    b.close()

httpd.shutdown()
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
