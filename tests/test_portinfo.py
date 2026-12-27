"""About the port: the Wikipedia card shows the next port only in the last 150 nm of the
leg, at the top of the page under the map, and never mid-ocean; credits the photo, keeps Wikipedia's text as text, and is simply absent without a file.

Also checks the real data/portinfo.json covers every port in the plan with a photo that
exists and the country facts, and that scripts/portdays.py fetches the forecast and the
rate only around a port call and keeps what it had when a fetch fails. Nothing goes on the
network.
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
sys.path.insert(0, str(ROOT / "scripts"))
import portdays as PD  # noqa: E402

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
    c = e.get("country") or {}
    if not (c.get("currency_code") and c.get("languages") and c.get("calling") and c.get("drives")):
        fails.append(f"{q['name']}: country facts incomplete: {c}")
check("Noronha pays in reais", real["Fernando de Noronha"]["country"]["currency_code"], "BRL")
check("Barbados drives on the left", real["Bridgetown"]["country"]["drives"], "left")
check("the US speaks English", real["New York City"]["country"]["languages"], ["English"])

# ---- portdays.py, against a fake network
pdir = Path(tempfile.mkdtemp())
(pdir / "ports.json").write_text(json.dumps({"ports": [
    {"name": "Isle", "lat": -3.8, "lon": -32.4, "tz": "America/Noronha",
     "arrive": "2026-12-29", "depart": "2027-01-02"}]}))
(pdir / "portinfo.json").write_text(json.dumps({"ports": {"Isle": {
    "country": {"currency_code": "BRL"}}}}))
asked, down = [], [False]


def fake(url):
    asked.append(url)
    if down[0]:
        raise OSError("down")
    if "open-meteo" in url:
        return {"daily": {"time": ["2026-12-29", "2026-12-30"], "weather_code": [3, 61],
                          "temperature_2m_max": [28, 27], "temperature_2m_min": [26, 25],
                          "precipitation_probability_max": [40, 80],
                          "wind_speed_10m_max": [8, 6]}}
    return {"result": "success", "time_last_update_utc": "x",
            "rates": {"BRL": 1, "NOK": 1.75, "EUR": 0.165, "USD": 0.176}}


PD.DATA, PD.get = pdir, fake
T = lambda d, h=12: datetime(2026, 12, d, h, tzinfo=timezone.utc)
check("a week out: nothing fetched", (PD.refresh(T(20)), asked), (False, []))
check("five days out: written", PD.refresh(T(24)), True)
pd = json.loads((pdir / "portdays.json").read_text())["ports"]["Isle"]
check("the forecast is for the stay", [x["d"] for x in pd["forecast"]],
      ["2026-12-29", "2026-12-30"])
check("asked from the day she arrives", "start_date=2026-12-29" in asked[0], True)
check("1 NOK buys 0.57 reais", pd["rate"]["per"]["NOK"], 0.5714)
asked.clear()
check("an hour later: nothing asked", (PD.refresh(T(24, 13)), asked), (False, []))
down[0] = True
PD.refresh(T(24, 16))
pd2 = json.loads((pdir / "portdays.json").read_text())["ports"]["Isle"]
check("network down: what we had is kept", pd2["forecast"], pd["forecast"])
down[0] = False
check("after she sails the port drops out", PD.refresh(datetime(2027, 1, 3, tzinfo=timezone.utc)), True)
check("...and the file is empty", json.loads((pdir / "portdays.json").read_text())["ports"], {})
shutil.rmtree(pdir, ignore_errors=True)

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
def latest(lat, sog=6.0):
    track = [(50, 10.0, 6.0), (25, (10.0 + lat) / 2, 6.0), (0, lat, sog)]
    if not sog:                       # a day lying still, so she counts as in port
        track[1:1] = [(24 - h, lat, 0.0) for h in range(0, 24, 3)]
    put("track.json", {"points": [
        {"t": (NOW - timedelta(hours=h)).strftime(Z), "lat": la, "lon": -30.0, "sog": v,
         "cog": 180} for h, la, v in track]})
    put("latest.json", {"ship": "Sørlandet", "updated_utc": stamp, "weather": {}, "position": {
        "lat": lat, "lon": -30.0, "sog_kn": sog, "cog_deg": 180, "seen_utc": stamp,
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
                               "file_page": "https://commons.wikimedia.org/wiki/File:x.jpg"},
              "country": {"currency": "Brazilian real", "currency_code": "BRL",
                          "languages": ["Portuguese"], "calling": "+55", "drives": "right"}}}})
put("portdays.json", {"ports": {"South": {
    "rate": {"code": "BRL", "per": {"NOK": 0.5697, "EUR": 6.0727, "USD": 5.6743}},
    "forecast": [{"d": day(d), "wc": 61, "tmax": 28.4, "tmin": 25.6, "rain_pct": 46,
                  "wind_ms": 8} for d in (-1, 3, 4)]}}})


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
    # 23 December: "Time & daylight" is gone; local time is a row in the Voyage plan where
    # "Reported draught" was.
    plan = pg.inner_text('details[data-fold="plan"]')
    check("no Time & daylight card", pg.locator('details[data-fold="time"]').count(), 0)
    check("local time in the plan, no draught", ("Local time" in plan, "draught" in plan.lower()),
          (True, False))
    check("and the clock runs", bool(__import__("re").fullmatch(
        r"\d\d:\d\d:\d\d", pg.inner_text("#shipclock"))), True)
    # The zone moved from the row's text into the clock's tooltip on 27 December 2026.
    check("at sea it is her own zone (30 W is UTC-2), not the port's",
          (pg.get_attribute("#shipclock", "title") or "").startswith("UTC-2 ·"), True)
    folded = lambda: pg.evaluate("document.body.classList.contains('mapfolded')")
    check("at sea the map is there", (folded(), pg.is_visible("#map"),
                                      pg.is_visible("#mapfold")), (False, True, False))
    latest(1.0)
    check("60 nm out: the card is there", visit(), 1)
    check("and it is the first card, under the map", pg.evaluate(
        "document.querySelector('#cards > *').dataset.fold"), "portinfo")
    if pg.locator(CARD).count():
        text = pg.inner_text(CARD)
        check("about the next port", "about south" in text.lower(), True)
        check("says how far", "60 nm to go" in text, True)
        check("currency and today's rate", "Brazilian real (BRL)" in text
              and "1 NOK = 0.57 BRL" in text and "1 EUR = 6.07 BRL" in text, True)
        check("phone code and traffic", "+55" in text and "drives on the right" in text, True)
        check("two days of forecast, not yesterday", pg.locator(f"{CARD} .staydays > div").count(), 2)
        check("credits the forecast and the rates",
              "Open-Meteo" in text and "Rates By Exchange Rate API" in text, True)
        check("Wikipedia's text stays text", "<b>in</b>" in text and "<script>" in text, True)
        check("nothing from it ran", pg.evaluate("window.hacked"), None)
        check("photo credited", "A. Photographer, CC BY-SA 3.0" in text, True)
        check("photo loaded", pg.evaluate(
            f"document.querySelector('{CARD} img').naturalWidth > 0"), True)
        check("links the article", pg.locator(
            f'{CARD} a[href="https://en.wikipedia.org/wiki/South"]').count(), 1)
        check("fits a phone", pg.evaluate("document.documentElement.scrollWidth"), 390)

    # In port: the map folds away, one button brings it back, and it stays open after that.
    latest(0.0, sog=0.0)
    visit()
    check("in port the map is folded", (folded(), pg.is_visible("#map")), (True, False))
    check("the port card is first", pg.evaluate(
        "document.querySelector('#cards > *').dataset.fold"), "portinfo")
    check("and says she is there", "where she is" in pg.inner_text(CARD), True)
    pg.click("#mapfold")
    pg.wait_for_timeout(400)
    check("the button opens it", (folded(), pg.is_visible("#map")), (False, True))
    check("and Leaflet has a real size", pg.evaluate(
        "document.getElementById('map').clientHeight > 100"), True)
    visit()
    check("still open after the page reloads", folded(), False)
    pg.click("#mapfold")
    check("and folds again", folded(), True)
    latest(1.0)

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
