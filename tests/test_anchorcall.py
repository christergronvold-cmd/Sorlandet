"""A call made at anchor is not given a planned date "Alongside".

Christer, 30 December 2026: at Fernando de Noronha they lie at anchor and go ashore by boat.
The voyage plan still read "Alongside 29 Dec (planned)". Nothing leaves the machine.
"""
import http.server
import json
import socketserver
import sys
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
fails = []


class Quiet(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(ROOT), **k)

    def log_message(self, *a):
        pass


socketserver.TCPServer.allow_reuse_address = True
httpd = socketserver.TCPServer(("127.0.0.1", 0), Quiet)
PORT = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
ports = json.loads((ROOT / "data" / "ports.json").read_text())
fen = next(q for q in ports["ports"] if q["name"] == "Fernando de Noronha")
if not fen.get("anchorage"):
    fails.append("Fernando de Noronha is not marked as a call at anchor")


def plan_text(anchorage):
    pj = json.loads(json.dumps(ports))
    for q in pj["ports"]:
        if q["name"] == "Fernando de Noronha":
            q["anchorage"] = anchorage
    with sync_playwright() as pw:
        b = pw.chromium.launch(args=["--no-sandbox"])
        pg = b.new_page(viewport={"width": 430, "height": 900})

        def route(r):
            u = r.request.url
            if not u.startswith("http://127.0.0.1"):
                return r.abort()
            if "/data/ports.json" in u:
                return r.fulfill(status=200, content_type="application/json", body=json.dumps(pj))
            return r.continue_()
        pg.route("**/*", route)
        pg.goto(f"http://127.0.0.1:{PORT}/index.html", wait_until="load")
        pg.wait_for_timeout(2500)
        t = pg.inner_text('details[data-fold="plan"]')
        b.close()
    return t


at_anchor = plan_text(True)
if "At anchor off" in at_anchor and "Alongside" in at_anchor:
    fails.append(f"a call at anchor still promises a berth: {at_anchor!r}")
httpd.shutdown()
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
