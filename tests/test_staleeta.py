"""The ETA follows the voyage plan (10:00 local unless a time is set) until the crew set one.

Christer, 27 December 2026: "ETA skal være etter planen som ligger i bunn med havner og datoer.
Hvis ikke klokkeslett er satt bruk 10:00 frem til eventuelt mannskapet endrer."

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
            e.children.length === 0 && e.textContent.trim() === 'ETA');
            return r ? r.parentElement.innerText : ''; }""")
        b.close()
    return t


from datetime import datetime, timedelta, timezone  # noqa: E402
now = datetime.now(timezone.utc)
fmt = lambda t: t.strftime("%d.%m %H:%M")
iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")

plan = json.loads((ROOT / "data" / "ports.json").read_text())["ports"]
nxt = next(q for q in plan if q["name"] == "Fernando de Noronha")
MON = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sept", "Oct", "Nov", "Dec"]
y, mo, dd = map(int, nxt["arrive"].split("-"))
want = f"{dd} {MON[mo]} {nxt.get('arrive_time', '10:00')}"

old = row_text({"destination": "BR FEN", "eta_text": fmt(now - timedelta(days=14)),
                "heard_utc": iso(now - timedelta(hours=8)),
                "log": [{"t": iso(now - timedelta(days=9)), "said": "BR FEN"}]})
check("with a leftover crew ETA, the plan's is shown", want in old and "13 Dec" not in old
      and "local time" in old, f"({old!r}, wanted {want})")
check("...with no commentary", "previous port" not in old and "crew" not in old, f"({old!r})")

none = row_text({"destination": "BR FEN", "heard_utc": iso(now - timedelta(hours=1)),
                 "log": [{"t": iso(now - timedelta(days=9)), "said": "BR FEN"}]})
check("with no crew ETA, the plan's at 10:00", want in none and "previous port" not in none,
      f"({none!r})")

crew_t = now + timedelta(days=2)
fresh = row_text({"destination": "BR FEN", "eta_text": fmt(crew_t),
                  "heard_utc": iso(now - timedelta(hours=1)),
                  "log": [{"t": iso(now - timedelta(days=9)), "said": "BR FEN"}]})
check("once the crew set one, theirs is shown, in UTC", crew_t.strftime("%H:%M") in fresh
      and "UTC" in fresh and "local time" not in fresh, f"({fresh!r})")

httpd.shutdown()
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
