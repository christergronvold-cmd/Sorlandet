"""No "No recent AIS message" banner while she is in port, until her departure day.

Christer, 30 December 2026, at anchor off Fernando de Noronha and eleven hours unheard:
"Vi kan fjerne ais meldingen frem til de reiser 2. jan ... Sett det som at de er i port."
Nothing leaves the machine.
"""
import http.server
import json
import socketserver
import sys
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
fails = []
latest = json.loads((ROOT / "data" / "latest.json").read_text())
ports = json.loads((ROOT / "data" / "ports.json").read_text())
track = json.loads((ROOT / "data" / "track.json").read_text())
fen = next(q for q in ports["ports"] if q["name"] == "Fernando de Noronha")
now = datetime.now(timezone.utc)
iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
# Her track ends at anchor in the bay, so the page has her in port there.
tr = json.loads(json.dumps(track))
tr["points"] = [p for p in tr["points"] if p["t"] < "2026-12-28T14:00:00Z"] + [
    {"t": iso(now - timedelta(hours=h)), "lat": -3.829, "lon": -32.4118, "sog": 0.1}
    for h in (30, 20, 11)]


class Quiet(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(ROOT), **k)

    def log_message(self, *a):
        pass


socketserver.TCPServer.allow_reuse_address = True
httpd = socketserver.TCPServer(("127.0.0.1", 0), Quiet)
PORT = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()


def look(depart):
    d = json.loads(json.dumps(latest))
    d["position"].update(lat=-3.829, lon=-32.4118, sog_kn=None, cog_deg=None, nav_status=None,
                         seen_utc=iso(now - timedelta(hours=11)))
    pj = json.loads(json.dumps(ports))
    for q in pj["ports"]:
        if q["name"] == fen["name"]:
            q["arrive"] = (date.today() - timedelta(days=3)).isoformat()
            q["depart"] = depart
    bodies = {"/data/latest.json": d, "/data/ports.json": pj, "/data/track.json": tr}
    with sync_playwright() as pw:
        b = pw.chromium.launch(args=["--no-sandbox"])
        pg = b.new_page(viewport={"width": 430, "height": 900})

        def route(r):
            u = r.request.url
            if not u.startswith("http://127.0.0.1"):
                return r.abort()
            for k, v in bodies.items():
                if k in u:
                    return r.fulfill(status=200, content_type="application/json",
                                     body=json.dumps(v))
            return r.continue_()
        pg.route("**/*", route)
        pg.goto(f"http://127.0.0.1:{PORT}/index.html", wait_until="load")
        pg.wait_for_timeout(2500)
        out = (pg.is_visible("#note"), pg.inner_text("#pill"), pg.inner_text("#sub"))
        b.close()
    return out


stay = look((date.today() + timedelta(days=3)).isoformat())
if stay[0]:
    fails.append(f"in port before her departure day the AIS banner still shows: {stay}")
if stay[1] != "in port" or "in port, so that is normal" not in stay[2]:
    fails.append(f"in port the pill and the line under the title should say so: {stay}")
gone = look((date.today() - timedelta(days=1)).isoformat())
if not gone[0]:
    fails.append(f"past her departure day eleven hours of silence should show again: {gone}")
httpd.shutdown()
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
