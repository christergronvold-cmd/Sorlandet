"""The equator is drawn on the map, with its label in view, and takes no taps.

Asked for on 22 December 2026, a day or two short of the crossing on the way to Fernando de
Noronha. Nothing leaves the machine.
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

    check("the equator is on the map", pg.evaluate("() => map.hasLayer(equator)"))
    check("it lies on latitude 0", pg.evaluate(
        "() => equator.getLatLngs().every(p => p.lat === 0)"))
    check("it takes no taps", pg.evaluate("() => equator.options.interactive === false"))

    # Seen from just north of it, as she was: the label is on the map and inside the view.
    pg.evaluate("() => { map.setView([2, -27], 6, { animate: false }); }")
    pg.wait_for_timeout(300)
    box = pg.evaluate("""() => {
        const l = document.querySelector('.equator-label span').getBoundingClientRect();
        const m = document.getElementById('map').getBoundingClientRect();
        return { inside: l.left >= m.left && l.right <= m.right && l.top >= m.top
                         && l.bottom <= m.bottom, text: l.width > 0 && l.height > 0 };
    }""")
    check("the label is drawn", box["text"])
    check("the label is inside the map", box["inside"])
    # ...and it follows the view east and west.
    pg.evaluate("() => { map.setView([1, 10], 6, { animate: false }); }")
    lng = pg.evaluate("() => equatorLabel.getLatLng().lng")
    check("the label follows the view", abs(lng - 10) < 0.5, f"(at {lng})")
    b.close()

httpd.shutdown()
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
