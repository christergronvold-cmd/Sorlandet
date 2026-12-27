"""The clock ashore at the port she is in or making for, on the map.

Asked for on 27 December 2026: parents need the time in the country the children ring from,
with its summer time, not the nautical zone. Nothing leaves the machine.
"""
import http.server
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
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(LOCAL) else r.abort())
    pg.goto(f"http://127.0.0.1:{PORT}/index.html", wait_until="load")
    pg.wait_for_timeout(2000)

    text = pg.evaluate("() => document.querySelector('.port-clock')?.innerText || ''")
    check("a port clock is on the map", re.search(r"· \d\d:\d\d \(UTC[+−]\d", text), f"({text!r})")
    # Read in the port's own zone (its tz in ports.json), so it agrees with the browser's own
    # clock for that zone.
    import json
    zones = {q["name"]: q.get("tz") for q in json.loads((ROOT / "data/ports.json").read_text())["ports"]}
    name = text.split(" · ")[0].strip()
    tz = zones.get(name)
    check("the clock is at a port in the plan", tz is not None, f"({name!r})")
    if tz:
        hm = pg.evaluate("tz => new Intl.DateTimeFormat('en-GB', {timeZone: tz, hour: '2-digit',"
                         " minute: '2-digit', hour12: false}).format(new Date())", tz)
        check("it is the port's own time", hm in text, f"({text!r}, {tz} says {hm})")
    b.close()

httpd.shutdown()
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
