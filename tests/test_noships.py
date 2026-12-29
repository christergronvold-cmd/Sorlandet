"""An empty ship list says so, plainly, instead of an empty sea.

14 December 2026. At anchor off Mindelo, aisstream, Open Waters and Pelyr all answered and
none of them heard a single ship: the free networks have no receiver there. The Ships button
drew nothing and the only word was a line of small grey print under the map - Christer took
it for a fault ("viser fortsatt ingen skip"). Now the note names the networks asked and says
none reaches her, in a colour that is read, and turning the ships on opens a word on the map.

Nothing here goes on the network: the page is served from a copy of the site.
"""
import http.server
import json
import shutil
import socketserver
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mapopen import open_map  # noqa: E402

LOCAL = ("http://127.0.0.1", "http://localhost")
ROOT = Path(__file__).resolve().parent.parent
fails = []

TMP = Path(tempfile.mkdtemp())
site = TMP / "site"
shutil.copytree(ROOT, site, ignore=shutil.ignore_patterns(".git", "tests", "scripts",
                                                          "__pycache__", ".cache"))
latest = json.loads((site / "data" / "latest.json").read_text())
plat, plon = latest["position"]["lat"], latest["position"]["lon"]
t = (datetime.now(timezone.utc) - timedelta(minutes=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
(site / "data" / "nearby_ships.json").write_text(json.dumps({
    "generated_utc": t, "source": "aisstream.io, openwaters.io, pelyr.com",
    "by_source": {"aisstream.io": 0, "openwaters.io": 0, "pelyr.com": 0},
    "centre": [plat, plon], "radius_nm": 30, "ships": []}), encoding="utf-8")


class Quiet(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(site), **k)

    def log_message(self, *a):
        pass


socketserver.TCPServer.allow_reuse_address = True
httpd = socketserver.TCPServer(("127.0.0.1", 0), Quiet)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{httpd.server_address[1]}/index.html"

errors = []
with sync_playwright() as pw:
    br = pw.chromium.launch(args=["--no-sandbox"])
    pg = br.new_context(viewport={"width": 1280, "height": 1400}).new_page()
    open_map(pg)
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(LOCAL) else r.abort())
    pg.goto(URL, wait_until="load")
    pg.wait_for_timeout(1500)
    pg.click("#shipstoggle")
    pg.wait_for_timeout(800)
    s = pg.evaluate("""() => {
        const n = document.getElementById('shipsnote');
        const p = document.querySelector('.leaflet-popup-content');
        return { hidden: n.hidden, note: n.textContent.replace(/\\s+/g, ' ').trim(),
                 empty: n.classList.contains('empty'), colour: getComputedStyle(n).color,
                 popup: p ? p.textContent.replace(/\\s+/g, ' ').trim() : '',
                 markers: document.querySelectorAll('.nearby-ship').length };
    }""")
    if s["hidden"] or not s["note"].startswith("No ships heard here"):
        fails.append(f"the note does not say no ships were heard: {s['note']!r}")
    for net in ("aisstream", "Open Waters", "Pelyr"):
        if net not in s["note"]:
            fails.append(f"the note does not name {net} among those asked: {s['note']!r}")
    if "7 min ago" not in s["note"]:
        fails.append(f"the note does not say when they were asked: {s['note']!r}")
    if "satellite" in s["note"] or "VesselFinder" not in s["note"]:
        fails.append(f"the note should point to VesselFinder without blaming the sea: {s['note']!r}")
    if not s["empty"] or s["colour"] == "rgb(0, 0, 0)":
        fails.append(f"the empty note is not marked out: {s}")
    if not s["popup"].startswith("No other ships heard here"):
        fails.append(f"turning the ships on opened no word on the map: {s['popup']!r}")
    if s["markers"]:
        fails.append("ships were drawn from an empty list")

    # Off and on: the note goes, and the word on the map comes back with it.
    pg.click("#shipstoggle")
    pg.wait_for_timeout(300)
    if not pg.evaluate("document.getElementById('shipsnote').hidden"):
        fails.append("the note stays with the ships turned off")
    br.close()
httpd.shutdown()
shutil.rmtree(TMP, ignore_errors=True)

if errors:
    fails.append(f"the page threw: {errors[0][:200]}")
if fails:
    print("FAILURES")
    for f in fails:
        print(" -", f)
    raise SystemExit(1)
print("ALL CHECKS PASSED - an empty ship list names the networks asked and says so on the map")
