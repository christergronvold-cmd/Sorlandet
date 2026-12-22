"""The days in port: the weather forecast for the stay and today's exchange rate.

Written to data/portdays.json by the job, for the port she is about to reach or is lying
in - nothing for ports weeks away, which the page does not show anyway (the port card only
appears on the doorstep). A port is "near" from LEAD_DAYS before its planned arrival until
its planned departure.

Both sources are open and need no key:
  - the forecast from Open-Meteo, the same service the rest of the page's weather is from,
    one row per day of the stay, in the port's own time zone;
  - the rate from open.er-api.com (ExchangeRate-API's free endpoint, updated once a day,
    "Rates By Exchange Rate API" credited on the page as its terms ask).

The forecast is refreshed every FORECAST_EVERY_H hours, the rate every RATE_EVERY_H; a
failed fetch keeps what we had.
"""
import json
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
UA = "SorlandetVoyageTracker/1.0 (static family tracking page)"
LEAD_DAYS = 5
FORECAST_EVERY_H = 3
RATE_EVERY_H = 12
FORECAST_DAYS = 15          # Open-Meteo goes 16 days out, counting today
# What the local currency is shown against. The page is read in Norway and abroad.
RATE_BASES = ("NOK", "EUR", "USD")
Z = "%Y-%m-%dT%H:%M:%SZ"


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def load(name, default=None):
    try:
        return json.loads((DATA / name).read_text())
    except (OSError, ValueError):
        return default


def near_ports(ports, today):
    return [q for q in ports
            if q.get("arrive") and q.get("depart")
            and date.fromisoformat(q["arrive"]) - timedelta(days=LEAD_DAYS) <= today
            <= date.fromisoformat(q["depart"])]


def older_than(stamp, hours, now):
    if not stamp:
        return True
    return now - datetime.strptime(stamp, Z).replace(tzinfo=timezone.utc) >= timedelta(hours=hours)


def forecast(port, today):
    start = max(today, date.fromisoformat(port["arrive"]))
    end = min(date.fromisoformat(port["depart"]), today + timedelta(days=FORECAST_DAYS))
    if end < start:
        return []
    q = urllib.parse.urlencode({
        "latitude": port["lat"], "longitude": port["lon"],
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                 "precipitation_probability_max,wind_speed_10m_max",
        "timezone": port.get("tz") or "auto", "wind_speed_unit": "ms",
        "start_date": start.isoformat(), "end_date": end.isoformat()})
    d = get("https://api.open-meteo.com/v1/forecast?" + q)["daily"]
    rows = []
    for i, day in enumerate(d["time"]):
        rows.append({"d": day, "wc": d["weather_code"][i],
                     "tmax": d["temperature_2m_max"][i], "tmin": d["temperature_2m_min"][i],
                     "rain_pct": d["precipitation_probability_max"][i],
                     "wind_ms": d["wind_speed_10m_max"][i]})
    return rows


def rates(code):
    """How many of the local currency one NOK, EUR and USD buy. None if it is one of them
    for all three, which it never is - the euro still has NOK and USD."""
    d = get(f"https://open.er-api.com/v6/latest/{urllib.parse.quote(code)}")
    if d.get("result") != "success":
        raise RuntimeError(d.get("error-type") or "no result")
    out = {}
    for base in RATE_BASES:
        if base != code and d["rates"].get(base):
            out[base] = round(1 / d["rates"][base], 4)
    return {"code": code, "per": out, "as_of": d.get("time_last_update_utc")}


def refresh(now=None):
    """Bring data/portdays.json up to date. Returns True when the file was written."""
    now = now or datetime.now(timezone.utc)
    today = now.date()
    plan = (load("ports.json", {}) or {}).get("ports") or []
    info = (load("portinfo.json", {}) or {}).get("ports") or {}
    old = (load("portdays.json", {}) or {}).get("ports") or {}
    out, changed = {}, False
    for port in near_ports(plan, today):
        name = port["name"]
        e = dict(old.get(name) or {})
        if older_than(e.get("forecast_utc"), FORECAST_EVERY_H, now):
            try:
                e["forecast"], e["forecast_utc"] = forecast(port, today), now.strftime(Z)
                changed = True
            except Exception as exc:
                print(f"  ! port forecast for {name} failed ({exc}) - keeping what we had",
                      file=sys.stderr)
        code = ((info.get(name) or {}).get("country") or {}).get("currency_code")
        if code and older_than(e.get("rate_utc"), RATE_EVERY_H, now):
            try:
                e["rate"], e["rate_utc"] = rates(code), now.strftime(Z)
                changed = True
            except Exception as exc:
                print(f"  ! exchange rate {code} failed ({exc}) - keeping what we had",
                      file=sys.stderr)
        if e:
            out[name] = e
    if set(out) != set(old):
        changed = True               # a port has come into range or dropped out of it
    if changed:
        (DATA / "portdays.json").write_text(json.dumps(
            {"generated_utc": now.strftime(Z), "ports": out}, ensure_ascii=False, indent=1) + "\n")
    return changed


if __name__ == "__main__":
    print("written" if refresh() else "nothing to do")
