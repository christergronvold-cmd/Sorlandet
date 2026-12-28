"""The plan line drops the leg she is finishing once she is within 15 nm of its port.

Christer, 28 December 2026, after the sailing course stopped 15 nm out: "Tenker at vi også
kan stoppe planlinjen samtidig." Nothing leaves the machine.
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
latest = json.loads((ROOT / "data" / "latest.json").read_text())
fen = next(q for q in json.loads((ROOT / "data" / "ports.json").read_text())["ports"]
           if q["name"] == "Fernando de Noronha")
entry = fen["waypoints"][-2]                       # a point only the leg into FEN uses


def plan_points(lat, lon):
    d = json.loads(json.dumps(latest))
    d["position"].update(lat=lat, lon=lon)
    with sync_playwright() as pw:
        b = pw.chromium.launch(args=["--no-sandbox"])
        pg = b.new_page(viewport={"width": 430, "height": 900})
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))

        def route(r):
            u = r.request.url
            if not u.startswith("http://127.0.0.1"):
                return r.abort()
            if "/data/latest.json" in u:
                return r.fulfill(status=200, content_type="application/json", body=json.dumps(d))
            return r.continue_()
        pg.route("**/*", route)
        pg.goto(f"http://127.0.0.1:{PORT}/index.html", wait_until="load")
        pg.wait_for_timeout(2500)
        pts = pg.evaluate("""() => { const out = [];
            map.eachLayer(l => { if (l.getLatLngs && (l.options.dashArray === "2,6"
              || l.options.dashArray === "7,5"))
              out.push(...l.getLatLngs().flat(3).map(x => [x.lat, x.lng])); });
            return out; }""")
        b.close()
    fails.extend(f"page error: {e}" for e in errs)
    return pts


def has(pts, w):
    return any(abs(a - w[0]) < 1e-6 and abs(b - w[1]) < 1e-6 for a, b in pts)


far = plan_points(-2.0, -30.3)
near = plan_points(-3.725, -32.22)
# 28 December 2026, 8.7 nm out and already "at" the port: the dashed run in and the plan
# line's last approach point were both still drawn.
inside = plan_points(-3.7548, -32.2894)
for w in fen["waypoints"][1:] + [[fen["lat"], fen["lon"]]]:
    if has(inside, w):
        fails.append(f"8.7 nm out a line still runs to {w}")
if not has(far, entry):
    fails.append(f"60 nm out the leg into Fernando de Noronha should be on the plan line")
if has(near, entry):
    fails.append("14 nm out the leg into Fernando de Noronha should be gone from the plan line")
if not has(near, [6.1, -55.2]):
    fails.append("the legs after it should still be drawn")
httpd.shutdown()
if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
