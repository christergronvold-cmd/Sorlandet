"""About the port: the Wikipedia card shows the next port only in the last 150 nm of the
leg, at the top of the page under the map, and never mid-ocean; credits the photo, keeps Wikipedia's text as text, and is simply absent without a file.

Also checks the real data/portinfo.json covers every port in the plan with a photo that
exists. Nothing goes on the network.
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

ROOT = Path(__file__).resolve().parent.parent
fails = []


def check(label, got, want):
    if got != want:
        fails.append(f"{label}: got {got!r}, wanted {want!r}")


# The committed file: every planned port has an entry, every photo is on disk and credited.
real = json.loads((ROOT / "data" / "portinfo.json").read_text())["ports"]
for q in json.loads((ROOT / "data" / "ports.json").read_text())["ports"]:
    e = real.get(q["name"])
    if not e:
        fails.append(f"no portinfo for {q['name']}")
        continue
    if not e.get("extract") or not e.get("url", "").startswith("https://en.wikipedia.org/"):
        fails.append(f"{q['name']}: no text or no link")
    if e.get("image"):
        if not (ROOT / e["image"]).is_file():
            fails.append(f"{q['name']}: {e['image']} is missing")
        if not (e.get("image_credit") or {}).get("license"):
            fails.append(f"{q['name']}: photo without a licence")

tmp = Path(tempfile.mkdtemp()) / "site"
shutil.copytree(ROOT, tmp,
                ignore=shutil.ignore_patterns(".git", "tests", "scripts", "__pycache__"))
data = tmp / "data"
put = lambda n, v: (data / n).write_text(json.dumps(v), encoding="utf-8")
NOW = datetime.now(timezone.utc).replace(microsecond=0)
Z = "%Y-%m-%dT%H:%M:%SZ"
stamp = NOW.strftime(Z)
day = lambda d: (NOW + timedelta(days=d)).strftime("%Y-%m-%d")

put("ports.json", {"ports": [
    {"name": "North", "country": "X", "lat": 10.0, "lon": -30.0, "arrive": "2026-01-01",
     "depart": day(-3)},
    {"name": "South", "country": "X", "lat": 0.0, "lon": -30.0, "arrive": day(3),
     "depart": day(6)}]})
def latest(lat):
    put("track.json", {"points": [
        {"t": (NOW - timedelta(hours=h)).strftime(Z), "lat": la, "lon": -30.0, "sog": 6.0,
         "cog": 180} for h, la in ((50, 10.0), (25, (10.0 + lat) / 2), (0, lat))]})
    put("latest.json", {"ship": "Sørlandet", "updated_utc": stamp, "weather": {}, "position": {
        "lat": lat, "lon": -30.0, "sog_kn": 6.0, "cog_deg": 180, "seen_utc": stamp,
        "source": "foundation"}})


latest(5.0)
photo = real["Fernando de Noronha"]
put("portinfo.json", {"ports": {
    "North": {"title": "North", "description": "Where she left", "extract": "Cold.",
              "url": "https://en.wikipedia.org/wiki/North"},
    "South": {"title": "South", "description": "Island <b>in</b> the sea",
              "extract": "Warm & <script>window.hacked=1</script> sunny.",
              "url": "https://en.wikipedia.org/wiki/South", "image": photo["image"],
              "image_credit": {"author": "A. Photographer", "license": "CC BY-SA 3.0",
                               "file_page": "https://commons.wikimedia.org/wiki/File:x.jpg"}}}})


class Quiet(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(tmp), **kw)

    def log_message(self, *a):
        pass


httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Quiet)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{httpd.server_address[1]}/index.html"
CARD = 'details[data-fold="portinfo"]'
with sync_playwright() as pw:
    b = pw.chromium.launch(args=["--no-sandbox"])
    pg = b.new_page(viewport={"width": 390, "height": 844})
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith("http://127.0.0.1")
             else r.abort())

    def visit():
        pg.goto(URL)
        pg.wait_for_selector("#cards > *")
        pg.wait_for_timeout(800)
        return pg.locator(CARD).count()

    check("300 nm out: no card", visit(), 0)
    latest(1.0)
    check("60 nm out: the card is there", visit(), 1)
    check("and it is the first card, under the map", pg.evaluate(
        "document.querySelector('#cards > *').dataset.fold"), "portinfo")
    if pg.locator(CARD).count():
        text = pg.inner_text(CARD)
        check("about the next port", "about south" in text.lower(), True)
        check("says how far", "60 nm to go" in text, True)
        check("Wikipedia's text stays text", "<b>in</b>" in text and "<script>" in text, True)
        check("nothing from it ran", pg.evaluate("window.hacked"), None)
        check("photo credited", "A. Photographer, CC BY-SA 3.0" in text, True)
        check("photo loaded", pg.evaluate(
            f"document.querySelector('{CARD} img').naturalWidth > 0"), True)
        check("links the article", pg.locator(
            f'{CARD} a[href="https://en.wikipedia.org/wiki/South"]').count(), 1)
        check("fits a phone", pg.evaluate("document.documentElement.scrollWidth"), 390)

    info = json.loads((data / "portinfo.json").read_text())
    del info["ports"]["South"]
    put("portinfo.json", info)
    check("no entry for the next port, no card", visit(), 0)
    (data / "portinfo.json").unlink()
    check("no file, no card", visit(), 0)
    check("no errors on the page", errors, [])
    b.close()
httpd.shutdown()
shutil.rmtree(tmp.parent, ignore_errors=True)

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
