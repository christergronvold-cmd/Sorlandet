"""In port the Voyage plan takes the whole row, at sea half of it beside "How rough is it?".

29 December 2026, lying at Fernando de Noronha: there is no rough card in port, and the plan
stood alone on the left half of a wide window with nothing beside it. Alone it now spans
the row like the cards above and below it. At sea the two still share the row.
"""
import http.server
import json
import shutil
import socketserver
import sys
import tempfile
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ("http://127.0.0.1", "http://localhost")
fails = []


def measure(site, width):
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(site), **k)

        def log_message(self, *a):
            pass

    httpd = socketserver.TCPServer(("127.0.0.1", 0), Quiet)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    with sync_playwright() as pw:
        b = pw.chromium.launch(args=["--no-sandbox"])
        pg = b.new_page(viewport={"width": width, "height": 1200})
        pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(LOCAL) else r.abort())
        pg.goto(f"http://127.0.0.1:{httpd.server_address[1]}/index.html", wait_until="load")
        pg.wait_for_timeout(2500)
        got = pg.evaluate("""() => {
            const w = s => { const e = document.querySelector(s); return e ? Math.round(e.getBoundingClientRect().width) : null; };
            return { plan: w('.card.plan'), rough: w('[data-fold="rough"]'), grid: w('#cards'),
                     port: !document.getElementById('mapfold').hidden };
        }""")
        b.close()
    httpd.shutdown()
    return got


def site_with(in_port):
    tmp = Path(tempfile.mkdtemp()) / "site"
    shutil.copytree(ROOT, tmp, ignore=shutil.ignore_patterns(".git", "tests", "scripts", "__pycache__"))
    latest = json.loads((tmp / "data" / "latest.json").read_text())
    ports = json.loads((tmp / "data" / "ports.json").read_text())
    if not in_port:
        # Back on 25 December, mid-passage to Noronha: the track cut there, and the latest
        # fix is the last one she had then.
        track = json.loads((tmp / "data" / "track.json").read_text())
        track["points"] = [q for q in track["points"] if q["t"] < "2026-12-25T12:00:00Z"]
        (tmp / "data" / "track.json").write_text(json.dumps(track))
        last = track["points"][-1]
        latest["position"].update(lat=last["lat"], lon=last["lon"], sog_kn=6.0, cog_deg=220,
                                  seen_utc=last["t"])
        for q in ports["ports"]:
            if q["name"] == "Fernando de Noronha":
                q["arrive"], q["depart"] = "2027-01-29", "2027-02-02"
        (tmp / "data" / "ports.json").write_text(json.dumps(ports))
    else:
        noronha = next(q for q in ports["ports"] if q["name"] == "Fernando de Noronha")
        latest["position"].update(lat=noronha["lat"], lon=noronha["lon"], sog_kn=0.0)
    (tmp / "data" / "latest.json").write_text(json.dumps(latest))
    return tmp


for in_port in (True, False):
    site = site_with(in_port)
    try:
        g = measure(site, 1300)
    finally:
        shutil.rmtree(site.parent, ignore_errors=True)
    print("in port" if in_port else "at sea", g)
    if g["port"] != in_port:
        fails.append(f"the page did not read the fixture as {'in port' if in_port else 'at sea'}")
        continue
    if not g["plan"] or not g["grid"]:
        fails.append(f"no plan card ({g})")
    elif g["rough"] is None:
        if g["plan"] < g["grid"] - 4:
            fails.append(f"plan alone is {g['plan']}px of a {g['grid']}px row")
    elif g["plan"] > g["grid"] * 0.6:
        fails.append(f"plan beside the rough card takes {g['plan']}px of {g['grid']}px")
if fails:
    print("FAILURES")
    for f in fails:
        print(" -", f)
else:
    print("ALL CHECKS PASSED")
