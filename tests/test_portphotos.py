"""Photos from a port with no webcam stand where the camera would be, credited.

Christer, 30 December 2026: two pictures of her at anchor off Fernando de Noronha, by
Melanie and Kane, "i en egen seksjon, der det skulle vært web-kam", and in the album as well.
Nothing leaves the machine.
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
shore = json.loads((ROOT / "data" / "shore.json").read_text())
fen = [f for f in shore["frames"] if f.get("port") == "Fernando de Noronha"]
for f in fen:
    if not (ROOT / f["file"]).exists():
        fails.append(f"{f['file']} is in shore.json but not on disk")
if sorted(f.get("by") for f in fen) != ["Kane", "Melanie"]:
    fails.append(f"the Noronha photos should be credited to Melanie and Kane: {fen}")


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
    in_port = pg.evaluate("() => document.body.innerText.includes('At anchor off')"
                          " || document.body.innerText.includes('In port now')")
    card = pg.locator('details[data-fold="portphotos"]')
    text = card.first.inner_text() if card.count() else ""
    album = pg.evaluate("""() => [...document.querySelectorAll('h3.albumh')]
        .map(e => e.textContent.trim())""")
    b.close()
httpd.shutdown()
fails += [f"page error: {e}" for e in errs]
if in_port:
    if "photo Melanie" not in text or "photo Kane" not in text:
        fails.append(f"no credited photos card while she is at Noronha: {text!r}")
if not any(a.startswith("Fernando de Noronha") for a in album):
    fails.append(f"the photos are not in the album: {album}")
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
