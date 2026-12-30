"""The shore album runs in voyage order, newest port first: Lerwick, her first, at the bottom.

Christer, 30 December 2026: "Gjør rekkefølgen i foto album kronologisk. Så Lerwick må
nederst." The groups had been sorted by the frames' dates, and undated frames are dated when
they were added, which put Lerwick on top. Nothing leaves the machine.
"""
import http.server
import json
import socketserver
import sys
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
names = [q["name"] for q in json.loads((ROOT / "data" / "ports.json").read_text())["ports"]]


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
    pg = b.new_page()
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith("http://127.0.0.1")
             else r.abort())
    pg.goto(f"http://127.0.0.1:{PORT}/index.html", wait_until="load")
    pg.wait_for_timeout(2500)
    heads = pg.evaluate("""() => [...document.querySelectorAll('h3.albumh')]
        .map(e => e.textContent.split(' \\u00b7 ')[0].trim())""")
    b.close()
httpd.shutdown()
idx = [names.index(h) if h in names else -1 for h in heads]
known = [i for i in idx if i >= 0]
fails = []
if known != sorted(known, reverse=True):
    fails.append(f"the album is not in voyage order, newest port first: {heads}")
if "Lerwick" in heads and heads.index("Lerwick") != len(known) - 1:
    fails.append(f"Lerwick should be the last port in the album: {heads}")
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
