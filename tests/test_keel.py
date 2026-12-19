"""Under the keel: the file is right, is not fetched needlessly, and the page draws it.

Nothing goes on the network.
"""
import contextlib
import http.server
import io
import json
import shutil
import socketserver
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import keel as K  # noqa: E402

fails = []


def check(label, got, want):
    if got != want:
        fails.append(f"{label}: got {got!r}, wanted {want!r}")


tmp = Path(tempfile.mkdtemp()) / "site"
shutil.copytree(ROOT, tmp,
                ignore=shutil.ignore_patterns(".git", "tests", "scripts", "__pycache__"))
data = tmp / "data"
put = lambda n, v: (data / n).write_text(json.dumps(v), encoding="utf-8")
NOW = datetime.now(timezone.utc).replace(microsecond=0)
Z = "%Y-%m-%dT%H:%M:%SZ"
stamp = NOW.strftime(Z)

# Two ports ten degrees apart on a meridian, and her halfway: 300 of 600 nm.
put("ports.json", {"ports": [
    {"name": "North", "country": "X", "lat": 10.0, "lon": -30.0,
     "arrive": "2026-01-01", "depart": (NOW - timedelta(days=3)).strftime("%Y-%m-%d")},
    {"name": "South", "country": "X", "lat": 0.0, "lon": -30.0,
     "arrive": (NOW + timedelta(days=3)).strftime("%Y-%m-%d"),
     "depart": (NOW + timedelta(days=6)).strftime("%Y-%m-%d")}]})
put("track.json", {"points": [
    {"t": (NOW - timedelta(hours=h)).strftime(Z), "lat": la, "lon": -30.0, "sog": 6.0, "cog": 180}
    for h, la in ((50, 10.0), (25, 7.5), (0, 5.0))]})
put("ahead.json", {"to": "South", "route": [[5.0, -30.0], [0.0, -30.0]], "points": []})
put("latest.json", {"ship": "Sørlandet", "updated_utc": stamp, "weather": {}, "position": {
    "lat": 5.0, "lon": -30.0, "sog_kn": 6.0, "cog_deg": 180, "seen_utc": stamp,
    "source": "foundation"}})
(data / "keel.json").unlink(missing_ok=True)

calls, argo_down = [], [False]


def server(url):
    calls.append(url)
    if "opentopodata" in url:
        locs = parse_qs(urlparse(url).query)["locations"][0].split("|")
        return json.dumps({"results": [{"elevation": -4000.0} for _ in locs]})
    if argo_down[0]:
        raise OSError("down")
    if "distinct" in url:
        return ("platform_number,cycle_number,time,latitude,longitude\n,,UTC,d,d\n"
                f"far,1,{stamp},1.5,-30\nnear,2,{stamp},4,-30\n")
    body = "".join(f"{p},{28 - p / 100},1,1\n" for p in range(0, 2001, 50))
    return "pres,temp,pres_qc,temp_qc\nd,C,,\n" + body + "60,99,4,4\n"


K.DATA, K.get, K.time.sleep = data, server, lambda s: None
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    check("written when there is no file", K.refresh(now=NOW), True)
    k = json.loads((data / "keel.json").read_text())
    check("from and to", (k["from"], k["to"]), ("North", "South"))
    check("ten degrees is 600 nm", round(k["points"][-1][2] / 10), 60)
    check("a depth, not an elevation", k["points"][0][3], 4000)
    check("the nearest robot, not the first listed", k["float"]["id"], "near")
    check("the reading flagged bad is left out", max(c for _, c in k["float"]["profile"]) < 29, True)

    calls.clear()
    check("not due an hour later", K.refresh(now=NOW + timedelta(hours=1)), False)
    check("and nothing was asked", calls, [])
    argo_down[0] = True
    check("due after seven hours", K.refresh(now=NOW + timedelta(hours=7)), True)
    k = json.loads((data / "keel.json").read_text())
    check("Argo down: the robot we had is kept", (k["float"] or {}).get("id"), "near")
    check("another leg is due at once", K.due(k, "Elsewhere", NOW + timedelta(hours=7)), True)
    K.refresh(now=NOW + timedelta(days=20))
    check("...but not for ever", json.loads((data / "keel.json").read_text())["float"], None)
    argo_down[0] = False
    K.refresh(force=True, now=NOW)
    put("ahead.json", {"route_cleared": True})
    check("no route: the file is left alone", K.refresh(force=True, now=NOW), False)


class Quiet(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(tmp), **kw)

    def log_message(self, *a):
        pass


httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Quiet)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{httpd.server_address[1]}/index.html"
CARD = 'details[data-fold="keel"]'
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

    check("the card is there", visit(), 1)
    if pg.locator(CARD).count():
        text = pg.inner_text(CARD)
        check("her depth", "4,000 m of water" in text, True)
        check("the robot is 60 nm off", "came up 60 nm from where she is now" in text, True)
        check("both drawings", pg.locator(f"{CARD} svg").count(), 2)
        check("fits a phone", pg.evaluate("document.documentElement.scrollWidth"), 390)
        pg.focus("#keelbed svg")
        pg.keyboard.press("ArrowRight")
        check("ten miles on from halfway", pg.inner_text("#keelread")[:3], "310")

    k["float"] = None
    k["points"] = [[q[0], q[1] - 5, *q[2:]] for q in k["points"]]
    put("keel.json", k)
    check("a line 300 nm away is not hers", visit(), 0)
    (data / "keel.json").unlink()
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
