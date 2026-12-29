"""The nautical time zones are drawn on the map, named, and take no taps.

Asked for on 22 December 2026. Same rule as "Her own clock" on the card: the lines lie at
7.5 degrees and every fifteen from there. The card's "Zone changes at" row went the same day,
since the map now says it. Nothing leaves the machine.
"""
import http.server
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
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(LOCAL) else r.abort())
    pg.goto(f"http://127.0.0.1:{PORT}/index.html", wait_until="load")
    pg.wait_for_timeout(2000)

    check("the zone lines are on the map", pg.evaluate("() => map.hasLayer(zoneLines)"))
    check("they lie at 7.5 degrees and every fifteen", pg.evaluate(
        "() => zoneLines.getLatLngs().every(l => l[0].lng === l[1].lng"
        " && Math.abs(l[0].lng % 15) === 7.5)"))
    check("they take no taps", pg.evaluate("() => zoneLines.options.interactive === false"))

    def labels(lat, lon, zoom):
        pg.evaluate(f"() => {{ map.setView([{lat}, {lon}], {zoom}, {{ animate: false }}); }}")
        pg.wait_for_timeout(200)
        return pg.evaluate("""() => {
            const m = document.getElementById('map').getBoundingClientRect();
            return [...document.querySelectorAll('.zone-label span')].map(e => {
                const r = e.getBoundingClientRect();
                return { text: e.textContent, l: r.left, r: r.right,
                         inside: r.width > 0 && r.left >= m.left && r.right <= m.right
                                 && r.top >= m.top && r.bottom <= m.bottom };
            }).sort((a, b) => a.l - b.l);
        }""")

    # Astride 22.5 W, the line she crosses: one zone each side, in the right order.
    got = labels(2, -22.5, 6)
    check("each side is named", [g["text"] for g in got] == ["UTC-2", "UTC-1"], str(got))
    for zoom in (2, 3, 4, 6):
        got = labels(2, -25, zoom)
        check(f"there are labels at zoom {zoom}", bool(got))
        check(f"they are inside the map at zoom {zoom}", all(g["inside"] for g in got), str(got))
        check(f"they do not collide at zoom {zoom}",
              all(a["r"] <= b["l"] for a, b in zip(got, got[1:])), str(got))
    got = labels(0, 172.5, 5)
    check("the date line is not UTC+12 or +13", "UTC±12" in [g["text"] for g in got], str(got))
    check("no labels where they would not fit", labels(2, -25, 1) == [])
    check("the card does not repeat the map",
          "Zone changes at" not in pg.evaluate("() => document.querySelector('.wrap').textContent"))
    # In harbour a lone label would pass for the local time.
    check("no label without a line in view", labels(60.15, -1.14, 12) == [])
    b.close()

httpd.shutdown()
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
