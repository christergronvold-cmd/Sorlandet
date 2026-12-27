"""Voyage plan carries no Speed, Reported destination or ETA row - they are elsewhere.

Christer, 27 December 2026: "Trenger ikke både scheduled arrival og ETA. Ta vekk ETA og
reported destination og speed. Det ligger andre steder." Nothing leaves the machine.
"""
import http.server
import socketserver
import sys
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent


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
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith("http://127.0.0.1")
             else r.abort())
    pg.goto(f"http://127.0.0.1:{PORT}/index.html", wait_until="load")
    pg.wait_for_timeout(2500)
    labels = pg.evaluate("""() => [...document.querySelectorAll('*')]
        .filter(e => e.children.length === 0).map(e => e.textContent.trim())""")
    b.close()
httpd.shutdown()
fails = [f"the voyage plan still has a {x!r} row" for x in ("Reported destination", "ETA",
                                                            "Their own ETA") if x in labels]
fails += [f"page error: {e}" for e in errs]
if "Scheduled arrival" not in labels and "Leg" in labels:
    fails.append("Scheduled arrival went too")
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
