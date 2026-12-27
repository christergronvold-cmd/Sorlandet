"""The crew's own ETA is marked when it is a leftover from the previous leg.

27 December 2026: the AIS voyage record still said ETA 13 Dec 10:00 - her arrival at Mindelo -
nine days after the destination had been changed to BR FEN, and the page showed it as theirs
for Fernando de Noronha, "set 8 hours ago" (that was when it was last heard). Nothing leaves
the machine.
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
latest = json.loads((ROOT / "data" / "latest.json").read_text())


def row_text(voyage):
    d = dict(latest, voyage=voyage)
    with sync_playwright() as pw:
        b = pw.chromium.launch(args=["--no-sandbox"])
        pg = b.new_page(viewport={"width": 430, "height": 900})

        def route(r):
            u = r.request.url
            if not u.startswith(LOCAL):
                return r.abort()
            if "/data/latest.json" in u:
                return r.fulfill(status=200, content_type="application/json", body=json.dumps(d))
            return r.continue_()
        pg.route("**/*", route)
        pg.goto(f"http://127.0.0.1:{PORT}/index.html", wait_until="load")
        pg.wait_for_timeout(2000)
        t = pg.evaluate("""() => { const r = [...document.querySelectorAll('*')].find(e =>
            e.children.length === 0 && e.textContent.trim() === 'Their own ETA');
            return r ? r.parentElement.innerText : ''; }""")
        b.close()
    return t


from datetime import datetime, timedelta, timezone  # noqa: E402
now = datetime.now(timezone.utc)
fmt = lambda t: t.strftime("%d.%m %H:%M")
iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")

old = row_text({"destination": "BR FEN", "eta_text": fmt(now - timedelta(days=14)),
                "heard_utc": iso(now - timedelta(hours=8)),
                "log": [{"t": iso(now - timedelta(days=9)), "said": "BR FEN"}]})
check("a leftover ETA says it was for the previous port", "previous port" in old, f"({old!r})")
check("...and does not claim it was just set", "8 hours ago" not in old or "last heard" in old,
      f"({old!r})")

fresh = row_text({"destination": "BR FEN", "eta_text": fmt(now + timedelta(days=2)),
                  "heard_utc": iso(now - timedelta(hours=1)),
                  "log": [{"t": iso(now - timedelta(days=9)), "said": "BR FEN"}]})
check("a current ETA is shown as theirs", "as the crew set it" in fresh
      and "previous port" not in fresh, f"({fresh!r})")

httpd.shutdown()
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
