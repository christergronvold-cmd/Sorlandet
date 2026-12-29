#!/usr/bin/env python3
"""
Fetches the latest AIS position for the full-rigged ship Sørlandet (MMSI 257165000)
from aisstream.io, gets sea and land weather for that position from Open-Meteo, and
writes data/latest.json + data/track.json, which the web page reads.

Run by .github/workflows/update.yml every 20 minutes, or manually:

    export AISSTREAM_API_KEY=...      # free key from https://aisstream.io (closes 31 Dec 2026)
    export OPENWATERS_API_KEY=...     # free key from https://openwaters.io/ais/token/
    python3 scripts/update.py

Without a key the script runs in sample mode and writes made-up data, so you can
check that the page works before getting a key.
"""

from __future__ import annotations

import base64
import email.utils
import json
import math
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ------------------------------------------------------------------- settings

MMSI = os.environ.get("MMSI", "257165000")          # Sørlandet
IMO = os.environ.get("IMO", "5334561")              # Sørlandet
SHIP_NAME = os.environ.get("SHIP_NAME", "Sørlandet")

# The foundation runs its own position page, linked from fullriggeren.no under
# "Follow the ship". It serves a plain public JSON list of the last ~500 fixes -
# no key, and whitelisted to this ship's IMO. Set FOUNDATION_URL="" to switch off.
FOUNDATION_URL = os.environ.get(
    "FOUNDATION_URL", f"https://raptor.warrisk.tech/position/{IMO}")

# How long to listen to the AIS stream per run (seconds).
LISTEN_SECONDS = int(os.environ.get("LISTEN_SECONDS", "240"))

# Track thinning: full detail while it is fresh, coarser as it ages, so the
# file the page downloads stays small over a nine-month voyage.
THIN_RULES = [(7, 2), (30, 30), (120, 120), (10000, 360)]  # (days old, minutes between)

# A new track point is stored only if the ship has moved at least this many nautical
# miles, or at least this many minutes have passed since the previous point.
MIN_MOVE_NM = float(os.environ.get("MIN_MOVE_NM", "0.15"))
MIN_GAP_MIN = float(os.environ.get("MIN_GAP_MIN", "8"))

# AIS reports speed over ground in tenths of a knot, and 1023 (102.3 kn) means "not
# available". Some receivers pass that straight through, and a few emit other junk. None of
# it is a speed, and any of it becomes a permanent record on a page that keeps a maximum.
SOG_MAX_PLAUSIBLE = float(os.environ.get("SOG_MAX_PLAUSIBLE", "20"))
# The ship's own feed carries positions only, so speed there has to be worked out from the
# step between two fixes. Over a short step that number is mostly noise: the chord between
# two positions is the shortest path, so a curve reads low, while a metre or two of receiver
# error divided by thirty seconds reads high. Two minutes is the shortest step worth using.
MIN_DERIVE_SEC = float(os.environ.get("MIN_DERIVE_SEC", "120"))


def clean_sog(value) -> float | None:
    """A transmitted speed, or None if what arrived cannot be one."""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v < 0 or v >= SOG_MAX_PLAUSIBLE:
        return None
    return v

# How far back the rewind slider can reach. Open-Meteo serves past hours from the same
# endpoints through past_days, so this needs no separate historical API and no key.
WAKE_HOURS = int(os.environ.get("WAKE_HOURS", "48"))

USER_AGENT = os.environ.get(
    "CONTACT_UA", "sorlandet-tracker/1.0 (family project; contact: change-me@example.com)"
)

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
LATEST = DATA / "latest.json"
TRACK = DATA / "track.json"
WIND = DATA / "wind.json"
WAVES = DATA / "waves.json"
HISTORY = DATA / "history.json"

# -------------------------------------------------------------------- helpers


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_iso() -> str:
    return now_utc().strftime("%Y-%m-%d")


def parse_iso(s: str) -> datetime:
    s = s.strip().replace("Z", "+00:00")
    # aisstream sometimes sends nanoseconds: 2026-08-26 10:11:12.123456789 +0000 UTC
    s = s.replace(" +0000 UTC", "+00:00").replace(" ", "T", 1)
    if "." in s:
        head, _, tail = s.partition(".")
        frac = "".join(ch for ch in tail if ch.isdigit())[:6]
        rest = tail[len(frac):] if tail[len(frac):].startswith(("+", "-")) else "+00:00"
        s = f"{head}.{frac}{rest}"
    return datetime.fromisoformat(s).astimezone(timezone.utc)


def nm_between(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance in nautical miles."""
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * 6371.0088 * math.asin(math.sqrt(h)) / 1.852


def bearing(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Initial great-circle course from a to b, in degrees true."""
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlon = lon2 - lon1
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _http(url: str, headers: dict | None = None, timeout: int = 30) -> tuple[int, dict, bytes]:
    """One GET. Returns (status, headers with lower-case names, body) for ANY status.

    An error status is an answer, not an exception: the body of a 429 says why, and that
    is the line the log needs. Only "no answer at all" - DNS, TLS, timeout - raises.
    This is also the one seam the tests replace, so every caller above it runs for real.
    """
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read() or b""
        except Exception:
            body = b""
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, body


def _why(body: bytes) -> str:
    """The server's own words for a refusal, on one short line."""
    try:
        text = body.decode("utf-8", "replace").strip()
    except Exception:
        return ""
    try:
        doc = json.loads(text)
        if isinstance(doc, dict) and doc.get("reason"):
            text = str(doc["reason"])
    except ValueError:
        pass
    return " ".join(text.split())[:200]


def get_json(url: str, timeout: int = 30) -> dict | None:
    """GET and decode. On failure, logs the host, the HTTP status and the reason given.

    It used to log only "could not fetch <url>: <exception>", and on 13 November the wind
    went null for hours with nothing on record to say whether Open-Meteo had answered
    429, 400 or not at all.
    """
    where = url.split("?")[0]
    try:
        status, _, body = _http(url, timeout=timeout)
    except Exception as exc:
        print(f"  ! could not fetch {where}: no answer ({exc})", file=sys.stderr)
        return None
    if not 200 <= status < 300:
        print(f"  ! could not fetch {where}: HTTP {status} {_why(body)}".rstrip(), file=sys.stderr)
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError as exc:
        print(f"  ! could not fetch {where}: HTTP {status} but not JSON ({exc})", file=sys.stderr)
        return None


def read_json(path: Path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback


def write_json(path: Path, payload, compact: bool = False) -> None:
    """Write JSON. compact=True drops the indentation, which is 28 % of track.json -
    worth it for the one file every phone downloads and nobody reads by hand."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if compact:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    else:
        body = json.dumps(payload, ensure_ascii=False, indent=1)
    path.write_text(body + "\n", encoding="utf-8")


# --------------------------------------------------- the foundation's own feed


def fetch_from_foundation() -> list[dict]:
    """Read the foundation's own position list.

    It answers with an array of [timestamp, GeoJSON Point] pairs - roughly 500 fixes,
    about one every seven minutes, a rolling window of the last two to three days.
    Speed and course are not published, so they are computed from consecutive fixes.
    """
    if not FOUNDATION_URL:
        return []

    raw = get_json(FOUNDATION_URL, timeout=30)
    if raw is not None and not isinstance(raw, list):
        print("  ! the foundation's feed did not answer with a list of positions")
        return []
    if not raw:
        return []

    fixes: list[dict] = []
    for row in raw:
        try:
            when, geom = row[0], row[1]
            lon, lat = float(geom["coordinates"][0]), float(geom["coordinates"][1])
            stamp = iso(parse_iso(when))
        except (TypeError, ValueError, KeyError, IndexError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        fixes.append({"lat": lat, "lon": lon, "sog_kn": None, "cog_deg": None,
                      "heading_deg": None, "seen_utc": stamp, "source": "foundation"})

    fixes.sort(key=lambda f: f["seen_utc"])

    # Speed and course from the step between neighbours, so the page still has both. This is
    # geometry, not something the ship said, and it is marked as such: a straight line
    # between two fixes is the shortest path, so a ship sailing a curve always reads slower
    # than she was going, while receiver error over a short step reads faster. Downstream
    # must never let one of these set a speed record - see `derived` below.
    derived = 0
    for i in range(1, len(fixes)):
        a, b = fixes[i - 1], fixes[i]
        try:
            seconds = (parse_iso(b["seen_utc"]) - parse_iso(a["seen_utc"])).total_seconds()
        except Exception:
            continue
        if not MIN_DERIVE_SEC <= seconds <= 3 * 3600:
            continue
        dist = nm_between((a["lat"], a["lon"]), (b["lat"], b["lon"]))
        speed = dist / (seconds / 3600)
        if speed < SOG_MAX_PLAUSIBLE:
            b["sog_kn"] = round(speed, 1)
            b["cog_deg"] = round(bearing((a["lat"], a["lon"]), (b["lat"], b["lon"])))
            b["sog_derived"] = True
            derived += 1

    if fixes:
        print(f"  -> foundation feed: {len(fixes)} positions, newest {fixes[-1]['seen_utc']}"
              f"; speed worked out for {derived} of them (marked as computed, not reported)")
    return fixes


# -------------------------------------------------------------- AIS position

# aisstream.io shuts down for good on 31 December 2026 - their own answer in GitHub issue
# aisstream/issues#387 on 3 December. Open Waters AIS copied its wire format on purpose:
# the same subscribe message and the same JSON at another address. So it is the same
# listener pointed somewhere else. While aisstream still runs, Open Waters listens
# alongside it if there is a key, so we know it works before we depend on it. From the
# first of January it is the only one.
AISSTREAM_URL = "wss://stream.aisstream.io/v0/stream"

# What each listener heard of her this round, by name: how many distinct fixes and the
# newest. Written to data/source_check.json so the sources can be weighed against each
# other over days, not guessed at from one log.
HEARD: dict[str, dict] = {}
SOURCE_CHECK_KEEP = 1000


def tally(name: str, points: list[dict], connected: bool | None = None,
          frames: int | None = None, error: str | None = None, drops: int = 0) -> None:
    """`connected` and `frames` tell "listened and heard nothing" from "never got in"."""
    row = {"n": len(points), "newest": max((p["seen_utc"] for p in points), default=None)}
    if connected is not None:
        row["connected"] = connected
    if frames is not None:
        row["frames"] = frames
    if error:
        row["error"] = error[:160]
    if drops:
        row["drops"] = drops
    HEARD[name] = row


def write_source_check(path: Path | None = None) -> None:
    """One line per round in data/source_check.json. Never raises."""
    path = path or (DATA / "source_check.json")
    try:
        rows = (read_json(path, {}) or {}).get("rounds") or []
        rows.append({"t": iso(now_utc()), "listen_s": LISTEN_SECONDS,
                     "heard": dict(sorted(HEARD.items()))})
        write_json(path, {"about": "fixes of her each source heard per round",
                          "rounds": rows[-SOURCE_CHECK_KEEP:]}, compact=True)
    except Exception as exc:                                        # noqa: BLE001
        print(f"  ! source check: {type(exc).__name__}: {exc}", file=sys.stderr)
OPENWATERS_URL = "wss://ais.openwaters.io/v0/stream"
AISSTREAM_ENDS = datetime(2027, 1, 1, tzinfo=timezone.utc)


def ais_streams(now: datetime | None = None) -> list[dict]:
    """The AIS streams to listen to now, the main one first. Empty: no key at all."""
    now = now or now_utc()
    out = []
    ais_key = os.environ.get("AISSTREAM_API_KEY", "").strip()
    ow_key = os.environ.get("OPENWATERS_API_KEY", "").strip()
    if ais_key and now < AISSTREAM_ENDS:
        out.append({"name": "aisstream", "url": AISSTREAM_URL, "key": ais_key,
                    "source": "aisstream.io"})
    if ow_key:
        out.append({"name": "Open Waters", "url": OPENWATERS_URL, "key": ow_key,
                    "source": "openwaters.io"})
    return out


def ais_open(connect, tries: int = 3, wait_s: float = 10.0, url: str = AISSTREAM_URL,
             name: str = "aisstream"):
    """Open the aisstream socket, and try again when the handshake is refused.

    On 4 and 5 December roughly every other connection failed with "timed out while
    waiting for handshake response" (and now and then an HTTP 503). The two listeners
    take turns - her own position for 29 minutes, the ships around her straight after -
    and a connection opened just after the last one closed was the one that failed. One
    try and give up cost a whole round: 12 of 23 rounds one night heard nothing of her
    from aisstream, and 15 of 23 heard no ships around her, which is why the map showed
    one boat where VesselFinder showed thirty.

    So a refused handshake is waited out and tried again - 10 s, then 20 s - before it is
    reported. Anything else is raised at once, as before.
    """
    last = None
    for i in range(max(1, tries)):
        try:
            # Open Waters asks every client to name itself; aisstream does not mind.
            return connect(url, open_timeout=30, ping_interval=20, ping_timeout=20,
                           user_agent_header=USER_AGENT)
        except Exception as exc:                                    # noqa: BLE001
            said = str(exc).lower()
            if not ("handshake" in said or "503" in said or "timed out" in said):
                raise
            last = exc
            if i + 1 < tries:
                print(f"  ! {name} refused the connection ({exc}) - trying again in"
                      f" {wait_s * 2 ** i:.0f} s", file=sys.stderr)
                time.sleep(wait_s * 2 ** i)
    raise last


def fetch_position_from_aisstream(api_key: str, on_position=None,
                                  stream: dict | None = None) -> tuple[dict | None, list[dict]]:
    """Listens on aisstream and collects EVERY position for our MMSI in the window.

    The ship transmits every few minutes in coastal waters. Sampling for a couple of
    minutes per run threw almost all of that away, so the window is now long and we
    keep the lot: the newest becomes the current position, the rest fill the track.

    `stream` is one of ais_streams(); left out, it is aisstream with `api_key`.

    Returns (newest position, all positions collected).
    """
    stream = stream or {"name": "aisstream", "url": AISSTREAM_URL, "key": api_key,
                        "source": "aisstream.io"}
    api_key, name = stream["key"], stream["name"]
    try:
        from websockets.sync.client import connect
    except ImportError:
        print("! missing the 'websockets' package (pip install websockets)", file=sys.stderr)
        return None, []

    subscribe = {
        "APIKey": api_key,
        "BoundingBoxes": [[[-90, -180], [90, 180]]],
        "FiltersShipMMSI": [MMSI],
    }

    collected: dict[str, dict] = {}          # keyed by timestamp, so duplicates fold
    static: dict = {}
    seen_total = seen_ours = 0
    connected, failed = False, None
    deadline = now_utc() + timedelta(seconds=LISTEN_SECONDS)

    print(f"* listening on {name} for up to {LISTEN_SECONDS}s ({LISTEN_SECONDS / 60:.0f} min) "
          f"for MMSI {MMSI} ...")
    # A dropped connection is joined again, not given up on: on 9-10 December both new
    # streams dropped mid-round now and then ("no close frame received or sent"), and the
    # rest of a twenty-nine minute round went unheard - once while she was coming in
    # under the Cape Verde receivers. Only a refusal from the server ends the round.
    refused, drops = False, 0
    while now_utc() < deadline and not refused:
        try:
            with ais_open(connect, url=stream["url"], name=name) as ws:
                ws.send(json.dumps(subscribe))
                print(f"  {name}: connected and subscribed")
                connected = True
                while now_utc() < deadline:
                    remaining = (deadline - now_utc()).total_seconds()
                    if remaining <= 0:
                        break
                    try:
                        raw = ws.recv(timeout=min(remaining, 120))
                    except TimeoutError:
                        continue                  # quiet stretch - keep waiting, do not give up
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue

                    if isinstance(msg, dict) and msg.get("error"):
                        print(f"! {name} returned an error: {msg['error']}", file=sys.stderr)
                        failed = str(msg["error"])
                        refused = True
                        break

                    seen_total += 1
                    meta = msg.get("MetaData") or {}
                    if str(meta.get("MMSI", "")) != MMSI:
                        continue
                    seen_ours += 1

                    kind = msg.get("MessageType")
                    body = (msg.get("Message") or {}).get(kind) or {}
                    if kind == "ShipStaticData":
                        dest = (body.get("Destination") or "").strip()
                        if dest:
                            static["destination"] = dest
                        # Message 5 also carries the voyage fields the crew set by hand. These
                        # are what a tracking site turns into "destination changed" events.
                        draught = body.get("MaximumStaticDraught")
                        if draught:
                            static["draught_m"] = round(float(draught), 1)
                        eta = body.get("Eta") or {}
                        if isinstance(eta, dict) and eta.get("Month"):
                            static["eta_text"] = (
                                f"{int(eta.get('Day') or 0):02d}.{int(eta.get('Month') or 0):02d} "
                                f"{int(eta.get('Hour') or 0):02d}:{int(eta.get('Minute') or 0):02d}")

                    lat = body.get("Latitude", meta.get("latitude"))
                    lon = body.get("Longitude", meta.get("longitude"))
                    if lat is None or lon is None:
                        continue
                    try:
                        seen = iso(parse_iso(str(meta.get("time_utc") or "")))
                    except Exception:
                        seen = iso(now_utc())

                    collected[seen] = {
                        "lat": round(float(lat), 5),
                        "lon": round(float(lon), 5),
                        "sog_kn": clean_sog(body.get("Sog")),
                        "cog_deg": body.get("Cog"),
                        "heading_deg": None if body.get("TrueHeading") in (511, None) else body.get("TrueHeading"),
                        "nav_status": body.get("NavigationalStatus"),
                        "seen_utc": seen,
                        "source": stream["source"],
                    }
                    # Offered to the notice while the round is still running. This listener
                    # holds the connection open for twenty-nine minutes and the rest of the
                    # job only thinks afterwards, so a fix that arrived two minutes in used
                    # to sit for twenty-seven before anybody looked at it. Nothing here may
                    # be allowed to break the listening, which is the job's real work.
                    if on_position is not None:
                        try:
                            on_position(collected[seen])
                        except Exception as exc:
                            print(f"  ! live notice check: {type(exc).__name__}: {exc}",
                                  file=sys.stderr)
        except Exception as exc:                  # network, TLS, dropped connection ...
            print(f"! error talking to {name}: {exc}", file=sys.stderr)
            failed = f"{type(exc).__name__}: {exc}"
        else:
            break                             # listened to the end of the window
        drops += 1
        wait = min(5 * 2 ** (drops - 1), 60, max(0.0, (deadline - now_utc()).total_seconds()))
        if wait <= 0:
            break
        print(f"  {name}: connection lost - joining again in {wait:.0f} s", file=sys.stderr)
        time.sleep(wait)

    print(f"  {name}: messages seen: {seen_total} total, {seen_ours} for MMSI {MMSI}, "
          f"{len(collected)} distinct positions")
    tally(name, list(collected.values()), connected, seen_total, failed, drops)
    if not collected:
        if seen_total == 0:
            print("  -> the stream sent nothing at all. Either the key was not accepted, "
                  "or no receiver reported any vessel in this window.")
        else:
            print("  -> no message for our MMSI in this window (normal outside coastal coverage)")
        return None, []

    ordered = [collected[t] for t in sorted(collected)]
    newest = ordered[-1]
    newest.update({k: v for k, v in static.items() if v})
    print(f"  -> {name}: newest position {newest['lat']}, {newest['lon']} at {newest['seen_utc']}")
    return newest, ordered


def collect_from_ais_stream(stream: dict, into: dict, lock) -> None:
    """A second AIS stream in a background thread, into the same pot as the rest."""
    _, pts = fetch_position_from_aisstream(stream["key"], stream=stream)
    with lock:
        for pt in pts:
            into.setdefault(pt["seen_utc"], pt)


# ------------------------------------------------- BarentsWatch live AIS (Norway)
# The Norwegian Coastal Administration's own AIS feed. Far denser than a volunteer
# network while the ship is in Norwegian waters, and silent once she leaves them -
# so it runs alongside aisstream rather than replacing it.

BW_TOKEN_URL = "https://id.barentswatch.no/connect/token"
BW_SSE = "https://live.ais.barentswatch.no/live/v1/sse/combined"
BW_LATEST = "https://live.ais.barentswatch.no/live/v1/latest/combined"


def bw_token() -> str | None:
    cid = os.environ.get("BW_CLIENT_ID", "").strip()
    secret = os.environ.get("BW_CLIENT_SECRET", "").strip()
    if not cid or not secret:
        return None
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials", "client_id": cid,
        "client_secret": secret, "scope": "ais",
    }).encode()
    req = urllib.request.Request(BW_TOKEN_URL, data=body, headers={
        "Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30, context=ssl.create_default_context()) as r:
            return json.loads(r.read())["access_token"]
    except Exception as exc:
        print(f"  ! BarentsWatch token failed: {exc}", file=sys.stderr)
        return None


def _bw_point(msg: dict) -> dict | None:
    lat = msg.get("latitude")
    lon = msg.get("longitude")
    t = msg.get("msgtime") or msg.get("msgTime")
    if lat is None or lon is None or not t:
        return None
    try:
        seen = iso(parse_iso(str(t)))
    except Exception:
        return None
    return {
        "lat": round(float(lat), 5),
        "lon": round(float(lon), 5),
        "sog_kn": clean_sog(msg.get("speedOverGround")),
        "cog_deg": msg.get("courseOverGround"),
        "heading_deg": None if msg.get("trueHeading") in (511, None) else msg.get("trueHeading"),
        "nav_status": msg.get("navigationalStatus"),
        "destination": (msg.get("destination") or "").strip() or None,
        "draught_m": msg.get("draught"),
        "seen_utc": seen,
        "source": "barentswatch",
    }


def collect_from_barentswatch(seconds: int, into: dict, lock) -> None:
    """Listens to the BarentsWatch SSE stream, filtered to our MMSI."""
    tok = bw_token()
    if not tok:
        print("* BarentsWatch: no credentials, skipping (aisstream alone)")
        return

    body = json.dumps({"mmsi": [int(MMSI)], "modelType": "Simple", "modelFormat": "Json"}).encode()
    req = urllib.request.Request(BW_SSE, data=body, headers={
        "Authorization": f"bearer {tok}", "Content-Type": "application/json",
        "Accept": "text/event-stream", "User-Agent": USER_AGENT})

    deadline = now_utc() + timedelta(seconds=seconds)
    got = 0
    mine: list[dict] = []
    connected, failed = False, None
    print(f"* BarentsWatch: opening the live stream for MMSI {MMSI} ...")
    try:
        with urllib.request.urlopen(req, timeout=60, context=ssl.create_default_context()) as r:
            connected = True
            for raw in r:
                if now_utc() >= deadline:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    msg = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if str(msg.get("mmsi", "")) != MMSI:
                    continue
                pt = _bw_point(msg)
                if pt:
                    with lock:
                        into[pt["seen_utc"]] = pt
                    got += 1
                    mine.append(pt)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:160]
        except Exception:
            pass
        print(f"  ! BarentsWatch stream: HTTP {exc.code} {exc.reason} {detail}", file=sys.stderr)
        failed = f"HTTP {exc.code} {exc.reason}"
    except Exception as exc:
        print(f"  ! BarentsWatch stream: {exc}", file=sys.stderr)
        # The stream ends at the read timeout when she is out of range; that is not a fault.
        if not connected:
            failed = f"{type(exc).__name__}: {exc}"
    print(f"* BarentsWatch: {got} positions from the Coastal Administration feed")
    tally("BarentsWatch", mine, connected, None, failed)


def bw_latest_position() -> dict | None:
    """One-shot fallback: the newest position BarentsWatch has, within 24 hours."""
    tok = bw_token()
    if not tok:
        return None
    body = json.dumps({"mmsi": [int(MMSI)], "modelType": "Simple", "modelFormat": "Json"}).encode()
    req = urllib.request.Request(BW_LATEST, data=body, headers={
        "Authorization": f"bearer {tok}", "Content-Type": "application/json",
        "Accept": "application/json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=45, context=ssl.create_default_context()) as r:
            rows = json.loads(r.read().decode("utf-8"))
    except Exception as exc:
        print(f"  ! BarentsWatch latest: {exc}", file=sys.stderr)
        return None
    rows = rows if isinstance(rows, list) else [rows]
    points = [pt for pt in (_bw_point(m) for m in rows if isinstance(m, dict)) if pt]
    if points:
        newest = sorted(points, key=lambda p: p["seen_utc"])[-1]
        print(f"  -> BarentsWatch latest: {newest['lat']}, {newest['lon']} at {newest['seen_utc']}")
        return newest
    return None


# ------------------------------------------------------------ Pelyr live AIS
# A third free network, on trial against the others (see data/source_check.json). Its
# own protocol, not aisstream's: the key goes in a header, the subscription names MMSI
# numbers, and every fix arrives as {"type": "position", "data": {...}}. Free plan: 50
# vessels, two streams, non-commercial use, and the credit line on the page.
PELYR_URL = "wss://stream.pelyr.com/v1/stream"


def _pelyr_point(d: dict) -> dict | None:
    lat, lon, t = d.get("lat"), d.get("lon"), d.get("rx_ts")
    if lat is None or lon is None or not t:
        return None
    try:
        seen = iso(parse_iso(str(t)))
    except Exception:
        return None
    hdg, nav = d.get("heading"), d.get("nav_status")
    pt = {
        "lat": round(float(lat), 5),
        "lon": round(float(lon), 5),
        "sog_kn": clean_sog(d.get("sog")),
        "cog_deg": None if d.get("cog") in (None, 360) else d.get("cog"),
        "heading_deg": None if hdg in (None, 511) else hdg,
        "nav_status": nav if isinstance(nav, int) else None,
        "seen_utc": seen,
        "source": "pelyr.com",
    }
    if (d.get("destination") or "").strip():
        pt["destination"] = d["destination"].strip()
    if d.get("draught"):
        pt["draught_m"] = round(float(d["draught"]), 1)
    eta = str(d.get("eta") or "")                       # "MM-DDTHH:MM", no year
    if len(eta) == 11 and eta[2] == "-" and eta[5] == "T":
        pt["eta_text"] = f"{eta[3:5]}.{eta[0:2]} {eta[6:11]}"
    return pt


def collect_from_pelyr(seconds: int, into: dict, lock, connect=None) -> None:
    """Listens to Pelyr's stream for our MMSI, into the same pot as the rest."""
    key = os.environ.get("PELYR_API_KEY", "").strip()
    if not key:
        print("* Pelyr: no PELYR_API_KEY, skipping")
        return
    if connect is None:
        try:
            from websockets.sync.client import connect
        except ImportError:
            print("  ! Pelyr: the 'websockets' package is missing", file=sys.stderr)
            return
    subscribe = {"type": "subscribe", "id": "sorlandet", "mmsi": [int(MMSI)],
                 "include_positionless": True, "fields": "full"}
    mine: dict[str, dict] = {}
    seen_total = 0
    connected, failed = False, None
    deadline = now_utc() + timedelta(seconds=seconds)
    print(f"* Pelyr: opening the live stream for MMSI {MMSI} ...")
    refused, drops = False, 0
    while now_utc() < deadline and not refused:     # a dropped stream is joined again
        try:
            with connect(PELYR_URL, open_timeout=30, ping_interval=20, ping_timeout=20,
                         user_agent_header=USER_AGENT,
                         additional_headers={"Authorization": f"Bearer {key}"}) as ws:
                ws.send(json.dumps(subscribe))           # within 5 s, or Pelyr closes
                connected = True
                while True:
                    left = (deadline - now_utc()).total_seconds()
                    if left <= 0:
                        break
                    try:
                        raw = ws.recv(timeout=min(left, 60))
                    except TimeoutError:
                        continue
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    kind = msg.get("type")
                    if kind == "error" or msg.get("error"):
                        print(f"  ! Pelyr said: {json.dumps(msg)[:200]}", file=sys.stderr)
                        failed = json.dumps(msg)
                        refused = True
                        break
                    seen_total += 1
                    d = msg.get("data")
                    if not isinstance(d, dict) or str(d.get("mmsi", "")) != MMSI:
                        continue
                    pt = _pelyr_point(d)
                    if pt:
                        mine[pt["seen_utc"]] = pt
                        with lock:
                            into.setdefault(pt["seen_utc"], pt)
        except Exception as exc:                                        # noqa: BLE001
            print(f"  ! Pelyr stream: {type(exc).__name__}: {exc}", file=sys.stderr)
            failed = f"{type(exc).__name__}: {exc}"
        else:
            break
        drops += 1
        wait = min(5 * 2 ** (drops - 1), 60, max(0.0, (deadline - now_utc()).total_seconds()))
        if wait <= 0:
            break
        print(f"  Pelyr: connection lost - joining again in {wait:.0f} s", file=sys.stderr)
        time.sleep(wait)
    print(f"* Pelyr: {seen_total} frames, {len(mine)} positions of her")
    tally("Pelyr", list(mine.values()), connected, seen_total, failed, drops)


# ------------------------------------------------- VesselFinder (paid, asked last)
# The only source on this page that costs money, so it is asked last, rarely, and under
# conditions it has to earn.
#
# The free ones are good and they are not enough. aisstream listens twenty-nine minutes
# in every thirty and hears her all over European waters - and heard nothing at all for
# the nine days around Madeira, because a community network needs a volunteer with a
# receiver and a remote island may not have one. The foundation's own feed is satellite
# and sparse: on 20 October its newest fix was twelve and a half HOURS old while she lay
# at anchor off Funchal. VesselFinder's API had her from twelve MINUTES earlier.
#
# That gap only matters in one place. The page opens the harbour cameras by asking which
# lens is nearest her, and it cannot answer that from a position half a day old - on 19
# October it opened a camera on the wrong side of Madeira for exactly that reason. Out in
# the ocean nobody is watching a camera and a stale dot is honest enough.
#
# So the rule, and it is the rule the credits were bought for: ask only when the free
# sources have gone quiet AND she is close enough to a port for a camera to care. One
# request per run at most. Terrestrial only - satellite costs ten credits against one and
# would be spent on the ocean, where it buys nothing we need.
#
# And one more condition, added after Alex sent the price list and the arithmetic became
# possible: ask only while she can still walk out of the shot. A position buys one thing
# here - which lens is nearest her - and a ship that has not moved cannot have changed the
# answer. The first version of this gate did not know that. At Funchal, where the free
# feeds went thirteen hours quiet while she lay at anchor for six days, it would have
# bought the same answer every thirty minutes for the whole stay: close to three hundred
# credits spent learning that a ship at anchor is still at anchor.
VF_KEY = os.environ.get("VESSELFINDER_KEY", "").strip()
VF_URL = os.environ.get("VF_URL", "https://api.vesselfinder.com/vessels")
# sat=1, and the reasoning is the opposite of what it looks like.
#
# 28 October, 13:40. VesselFinder's own page had her a minute old, thirty miles north-east
# of Madeira, 68 degrees, 8.4 knots, under way, and knew she had left Funchal at 09:24.
# Their API - asked forty-one times that day - handed back a fix from 16:45 the previous
# afternoon with her moored at the quay. Same company, same ship, twenty-one hours apart.
#
# Their documentation says: "Set sat=1 to request satellite positions (returned only if
# newer than the last terrestrial one)". So it is not a switch that buys satellite. It is
# a switch that stops them withholding it. Terrestrial still comes back when terrestrial
# is freshest, and still costs one credit; ten is charged only when a satellite position
# is actually the newest thing they have - which is the exact case this source exists for.
#
# The first version left it off to be thrifty, reasoning that satellite would be spent on
# the ocean where no camera is looking. That had the test the wrong way round. It is not
# about where she is. It is about whether anybody has heard her lately, and the gate above
# has already established that nobody has.
# Satellite is the SECOND question, never the first - Alex's own advice, 29 October:
# "I would suggest using sat=1 only when no usable data is provided with sat=0. This way
# you can minimise the 10 credit charges."
#
# sat=1 does return terrestrial at one credit when terrestrial is freshest, so it never
# over-charges outright. But it hands back a satellite position whenever satellite is
# merely NEWER - and a three-hour-old terrestrial fix is usually all this page needs.
# Paying ten credits to improve on it is paying for precision nobody asked for. So the
# shore stations are asked first, and the satellites only when the shore has nothing
# recent enough to be worth having.
VF_SAT = os.environ.get("VF_SAT", "1").strip()
# interval: "The maximum age of the returned positions (in minutes)" - their documentation,
# api.vesselfinder.com/docs/vessels.html. VesselFinder recommended it, 23 November, so we
# do not pay twice for the same satellite position: at sea the gate asks every four
# hours, and without it the answer to the second question can be the very position that
# was bought on the first. With interval=240 a position older than four hours is simply
# not returned. That is an answer, not a failure - nothing new has been heard - and the
# job goes on without counting it against the account (see _vf_nothing_new).
# Empty or 0 leaves the parameter off.
VF_INTERVAL = os.environ.get("VF_INTERVAL", "240").strip()
# What is left in the account, and until when.
#
# Nothing asked this before, and on 27 October it cost forty-one hours. The credits ran
# out at 16:45:27, seven seconds after the last good fix, and the only sign was a line in
# the log that nothing read. The receipt carries the failures now - but a failure is news
# that has already happened. The balance is news before it happens, and she is due in
# Sevilla on the same week Alex re-activated the key for.
#
# Asked once a day, not once a round. The status endpoint is not the vessels endpoint and
# is not believed to be charged, but it is asked sparingly on the assumption that it might
# be: one a day is a rounding error either way, and an unread balance is not.
VF_STATUS_URL = os.environ.get("VF_STATUS_URL", "https://api.vesselfinder.com/status")
VF_STATUS_EVERY_H = float(os.environ.get("VF_STATUS_EVERY_H", "20"))
VF_LOW_CREDITS = float(os.environ.get("VF_LOW_CREDITS", "150"))
VF_SOON_DAYS = float(os.environ.get("VF_SOON_DAYS", "4"))
# Either identifier works. This is kept only because it was a guess once, and the guess
# was wrong, and the comment is worth more than the switch.
#
# On 28 October the paid source froze: the same fix from 27 October 16:45, returned
# fifty-four times over forty-one hours, while VesselFinder's own website had her a
# minute old. I guessed coverage. Then I guessed sat. Then I guessed this - that AIS is
# broadcast with an MMSI and never an IMO, so their store must be keyed on MMSI and the
# IMO lookup had gone stale.
#
# All three were wrong, and Alex answered it in two lines: the credits expired at
# 2026-10-27 16:45:27 - seven seconds after the last fix we ever got - and every request
# after that returned an error. The timestamp did not freeze. The ACCOUNT stopped, and
# the thing I was reading was our own receipt file, which only ever held the last good
# answer and had no way to say that nothing had answered since.
#
# The job printed "nothing usable in the reply" to the log on every one of those
# fifty-four requests. I wrote that line. I never read it.
VF_BY = os.environ.get("VF_BY", "imo").strip().lower()
# Running in, half an hour is four miles and quite possibly a different camera, so that
# is how often this is worth a credit while she is moving...
VF_MOVING_MIN = float(os.environ.get("VF_MOVING_MIN", "30"))
# ...and this is how often while she is not. Not never: the point of still asking at all
# is to catch the hour she slips her anchor, because the free feeds may not.
VF_QUIET_H = float(os.environ.get("VF_QUIET_H", "6"))
# ...except on the two days a move is actually expected - the day she is due in and the
# day she is due to sail. Six hours is the right spacing for a ship that will still be
# there this evening; it is the wrong spacing for the morning she weighs anchor, when
# the whole point is to catch the hour it happens. On 22 October the free feeds went
# from 23:20 to 05:42 without a word, and she was due alongside at ten.
VF_WATCH_MIN = float(os.environ.get("VF_WATCH_MIN", "60"))
# ...and on the day she is due to SAIL, closer still. 17 December, Mindelo: asked at 13:27
# (moored, 0.0 kn), asked again at 14:33 - by then 1.2 nm out at 5.8 knots under sail. She
# had gone at about 14:15 and the notice went at 14:35, twenty minutes after. An hour is
# fine for catching an arrival; a departure is the moment itself. A ship at a quay is
# heard by the shore stations all the time, so every ask here returns a position and costs
# a credit - ten minutes is about 145 a day at most, less once she has gone and the under-
# way spacing takes over. "Hva blir regnestykket med hvert 10 min?" - "Ja gjør det".
VF_DEPART_MIN = float(os.environ.get("VF_DEPART_MIN", "10"))
# How near a port she must be for a fresh fix to change which CAMERA is open. Inside
# this, the cadence is set by what she is doing; outside it, by VF_SEA_H below.
VF_NEAR_NM = float(os.environ.get("VF_NEAR_NM", "50"))
# ...and out at sea.
#
# This used to be a hard stop: more than fifty miles from a port and the source was not
# asked at all, because "no camera is looking at her out there". Which is true, and was
# the wrong rule, because it let the camera question decide a position question. The dot
# on the map was built to be fresh. The cameras were built for the harbours. They are two
# purposes and they had been given one rule between them, and the dot was the one that
# lost: on 28 October she sailed from Funchal, crossed fifty miles by evening, and the
# page would then have shown the same position for a week.
#
# So out there she is still asked for, just slowly. And it costs only when it has to:
# the gate below never asks while anything fresher already exists, so a leg where the
# free sources keep arriving is a leg that pays nothing.
VF_SEA_H = float(os.environ.get("VF_SEA_H", "4"))
# ...but four hours was a guess made when the account held a few hundred credits. On 22
# November it was topped up to 9,572, to last until she is home on 29 May - and there is
# no prize for arriving in Kristiansand with three thousand of them unspent. So out at sea
# the spacing is worked out from the balance instead (vf_sea_spacing_h): what is left,
# less a reserve and what the port days will cost, spread over the sea days left in the
# plan. Asked again every round, from a balance the status check renews daily, so it
# steers itself: a leg where the free sources kept arriving spends less, and the spacing
# closes up; a leg that cost more opens it out.
VF_SEA_MIN_H = float(os.environ.get("VF_SEA_MIN_H", "2"))
# After an empty answer, ask again every round. VesselFinder charges per position
# returned, so an empty answer costs nothing ("a request that returns nothing costs no
# credits", their realtime-ais-data page) - and the interval keeps out what we already
# have, so the first answer that is not empty is a position nobody had.
VF_EMPTY_RETRY_MIN = float(os.environ.get("VF_EMPTY_RETRY_MIN", "5"))
VF_SEA_MAX_H = float(os.environ.get("VF_SEA_MAX_H", "6"))
VF_RESERVE = float(os.environ.get("VF_RESERVE", "300"))      # never planned to be spent
# ...and what happens when the money is short. VF_SEA_MAX_H used to be a hard ceiling, which
# meant a thin balance went on being spent every six hours whatever the sum said - and the
# close-in cadences (half an hour under way near a port) never looked at the balance at
# all. "Pass på at vi ikke går tom for kreditt hos VesselFinder før hun er i havn i
# Kristiansand", 4 December 2026. So: when the budget says seldom, it means seldom, up to
# once a day; and at the reserve, once a day is all anything gets, near a port or not.
VF_SEA_POOR_H = float(os.environ.get("VF_SEA_POOR_H", "24"))
VF_ASK_COST = float(os.environ.get("VF_ASK_COST", "11"))     # shore (1) then satellite (10)
VF_PORT_DAY_COST = float(os.environ.get("VF_PORT_DAY_COST", "10"))
# What counts as lying still, on the days the ship herself does not say: every fix we
# have from the last VF_STILL_BACK_H hours inside a VF_STILL_NM circle, and those fixes
# spanning at least VF_STILL_H of real time. The look-back is deliberately wider than
# the span, because while she lies at anchor the only fixes arriving are the ones this
# source buys - six hours apart - and a four-hour window would hold exactly one of them
# and conclude, wrongly, that we know nothing.
VF_STILL_BACK_H = float(os.environ.get("VF_STILL_BACK_H", "12"))
VF_STILL_H = float(os.environ.get("VF_STILL_H", "4"))
VF_STILL_NM = float(os.environ.get("VF_STILL_NM", "0.6"))
# The receipt. Every request this program makes is written here before it is made, so
# that the next run can see it, and so that a person can count the credits by hand.
VF_STATE = DATA / "vesselfinder.json"
# AIS navigational status, the few values that answer "is she going anywhere".
NAV_STOPPED = (1, 5)                      # at anchor, moored
NAV_UNDER_WAY = (0, 8)                    # under engine, under sail
NAV_WORDS = {0: "under engine", 1: "at anchor", 5: "moored", 8: "under sail"}


def _vf_time(raw: str) -> str | None:
    """Their stamps read "2026-10-20 11:10:17 UTC", which parse_iso does not take."""
    txt = (raw or "").strip().replace(" UTC", "").replace("Z", "")
    for shape in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return iso(datetime.strptime(txt, shape).replace(tzinfo=timezone.utc))
        except ValueError:
            continue
    try:
        return iso(parse_iso(raw))
    except Exception:
        return None


def _vf_nothing_new(body) -> bool:
    """True when the reply says, in effect, "no position younger than the interval".

    Their documentation does not say what that reply looks like, so this takes the shapes
    it can reasonably be - an empty list, an empty object, or rows for the ship with no
    AIS record in them - and nothing that carries an error. An error is an account or a
    request gone wrong, and that must still be counted and shouted about.
    """
    if body in ([], {}, None, ""):
        return body is not None
    rows = body if isinstance(body, list) else [body]
    for row in rows:
        if not isinstance(row, dict):
            return False
        low = {str(k).lower(): v for k, v in row.items()}
        if low.get("error") or low.get("errors") or low.get("message"):
            return False
        ais = row.get("AIS") if "AIS" in row else (row if "latitude" in low else None)
        if ais:                                  # a real record: not "nothing new"
            return False
    return True


def _vf_point(body) -> dict | None:
    """One position out of their reply, whatever shape it arrives in.

    Written from the documentation rather than from a reply this code has seen, so it
    takes the fields case-insensitively and refuses rather than guesses. The last time a
    fetcher here was written against a document instead of a server - the stills, in
    September - it ran for three weeks and brought back nothing.
    """
    rows = body if isinstance(body, list) else [body]
    for row in rows:
        if not isinstance(row, dict):
            continue
        ais = row.get("AIS") if isinstance(row.get("AIS"), dict) else row
        low = {str(k).lower(): v for k, v in ais.items()}
        lat, lon = low.get("latitude"), low.get("longitude")
        seen = _vf_time(str(low.get("timestamp") or ""))
        if lat is None or lon is None or not seen:
            continue
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        head = low.get("heading")
        # TER or SAT. Worth keeping and worth printing: a satellite record costs ten
        # credits against one, and this is the receipt that we are only ever buying the
        # cheap kind. If SAT ever appears in a log without &sat=1 having been sent, the
        # assumption this whole budget rests on is wrong.
        src = str(low.get("src") or "").strip().upper() or None
        return {
            "ais_src": src,
            "lat": round(lat, 5),
            "lon": round(lon, 5),
            "sog_kn": clean_sog(low.get("speed")),
            "cog_deg": low.get("course"),
            "heading_deg": None if head in (511, None, "") else head,
            "nav_status": low.get("navstat"),
            "destination": (str(low.get("destination") or "").strip() or None),
            "draught_m": low.get("draught"),
            "seen_utc": seen,
            "source": "vesselfinder",
        }
    return None


def _ports_in_reach(plan_ports: list, track_points: list) -> list:
    """The ports whose cameras could plausibly be pointed at her just now.

    Not "the next port". That was the first version of this test and it was wrong in a
    way that took a day to show: the moment the track registered her as ARRIVED at
    Funchal, next_port became Sevilla, 606 nm away, and the gate concluded that no
    camera was looking at her - while she lay at anchor a mile off the Funchal
    waterfront with eleven lenses on her. It is the Madeira route bug again in a
    different coat: a distance measured to the wrong port.

    Three ports can matter, and at most two of them at once: the one she is lying at,
    the one she is bound for, and - once she has sailed - the one she has just left,
    because the hour after she drops her lines is exactly when a harbour camera has
    something worth showing.
    """
    ports = plan_ports or []
    if not ports:
        return []
    st = voyage_state(ports, track_points)
    out = [q for q in (st.get("in_port"), st.get("to")) if q]
    done = st.get("done") or 0
    if not st.get("in_port") and 0 < done <= len(ports):
        out.append(ports[done - 1])
    return out


def _move_expected_today(reach: list) -> bool:
    """Is today a day the plan says she arrives somewhere or sails from somewhere?

    The plan is tentative and the page says so, but it is right about the SHAPE of the
    voyage even when it is a day or two out about the dates, and a day either way costs
    a few credits rather than a missed departure.
    """
    today = today_iso()
    return any(q.get(k) == today for q in (reach or []) for k in ("arrive", "depart"))


def _sail_expected_today(reach: list) -> bool:
    """Is today the day the plan says she sails from a port within reach?"""
    today = today_iso()
    return any(q.get("depart") == today for q in (reach or []))


def _lying_still(track_points: list) -> bool:
    """True when everything heard over the last few hours sits inside one small circle.

    Track points are written in the short shape - "t", "lat", "lon", "sog" - not the long
    one the fetchers hand round, which is why this reads "t" and not "seen_utc".

    One dot is never evidence of stillness. Neither is a handful of dots from the same
    minute: the window has to cover real time before "she has not moved" means anything,
    which is the difference between a ship at anchor and a ship we simply stopped hearing.
    """
    pts = [p for p in (track_points or []) if p.get("t") and p.get("lat") is not None]
    if len(pts) < 3:
        return False
    try:
        newest = parse_iso(pts[-1]["t"])
    except Exception:
        return False
    here = (float(pts[-1]["lat"]), float(pts[-1]["lon"]))
    covered_h = 0.0
    for q in reversed(pts):
        try:
            gap_h = (newest - parse_iso(q["t"])).total_seconds() / 3600
        except Exception:
            continue
        if gap_h > VF_STILL_BACK_H:
            break
        if nm_between(here, (float(q["lat"]), float(q["lon"]))) > VF_STILL_NM:
            return False
        covered_h = gap_h
    return covered_h >= VF_STILL_H


def _going_somewhere(track_points: list) -> bool:
    """Can she have moved out of the shot since we last looked?

    The ship's own answer first. VesselFinder returns NAVSTAT, the navigational status
    the bridge sets by hand - 1 at anchor, 5 moored, 0 under engine, 8 under sail - and
    at Funchal on 20 October she returned 1 at 0.3 knots, which is a ship at anchor
    saying so. But it is set by hand, and hands forget: a ship can lie at anchor all
    afternoon still broadcasting "under way". So the status is read for AGREEMENT rather
    than trusted alone - speed over the ground always wins the argument - and it is only
    consulted while that answer is still the freshest thing we hold.
    """
    last = read_json(VF_STATE, {}) or {}
    fix = last.get("fix_utc")
    freshest = False
    if fix:
        try:
            newest_track = max((parse_iso(q["t"]) for q in (track_points or []) if q.get("t")),
                               default=None)
            freshest = newest_track is None or parse_iso(fix) >= newest_track
        except Exception:
            freshest = False
    if freshest:
        sog, status = last.get("sog_kn"), last.get("nav_status")
        try:
            sog = None if sog is None else float(sog)
        except (TypeError, ValueError):
            sog = None
        if sog is not None and sog >= 1.0:
            return True
        if status in NAV_STOPPED and (sog is None or sog < 1.0):
            return False
        if sog is not None and sog < 0.5:
            return False
    return not _lying_still(track_points)


def _vf_balance(receipt: dict) -> dict:
    """Ask what is left in the account, at most once a day, and say so when it is little.

    Returns the fields to merge into the receipt. Everything here is best-effort: the
    shape of the reply is not something this program should be confident about, and a
    status call that fails must never stop the job asking for a position.
    """
    try:
        age_h = (now_utc() - parse_iso(receipt["status_utc"])).total_seconds() / 3600
    except Exception:
        age_h = 99999.0
    if age_h < VF_STATUS_EVERY_H:
        return {}
    try:
        body = get_json(f"{VF_STATUS_URL}?userkey={urllib.parse.quote(VF_KEY)}", timeout=20)
    except Exception as exc:
        print(f"  ! VesselFinder status: {type(exc).__name__}: {exc}", file=sys.stderr)
        return {"status_utc": iso(now_utc()), "status_error": str(exc)[:120]}
    row = body[0] if isinstance(body, list) and body else body
    if not isinstance(row, dict):
        print(f"  ! VesselFinder status: cannot read the reply ({str(body)[:120]})",
              file=sys.stderr)
        return {"status_utc": iso(now_utc()), "status_error": str(body)[:120]}
    got = {str(k).upper(): v for k, v in row.items()}
    out = {"status_utc": iso(now_utc()), "status_error": None,
           "credits": got.get("CREDITS"), "expires": got.get("EXPIRATION_DATE")}

    left = None
    try:
        left = float(out["credits"])
    except (TypeError, ValueError):
        pass
    days = None
    try:
        days = (parse_iso(str(out["expires"]).replace(" ", "T") + "Z"
                          if "T" not in str(out["expires"]) else str(out["expires"]))
                - now_utc()).total_seconds() / 86400
    except Exception:
        pass
    print(f"  -> VesselFinder account: {out['credits']} credits, expires"
          f" {out['expires']}" + (f" ({days:.1f} days)" if days is not None else ""))

    worry = []
    if left is not None and left < VF_LOW_CREDITS:
        worry.append(f"{left:.0f} credits left")
    elif left is not None:
        # Months early, not at the last 150: will what is left pay for the rest of the
        # voyage at the SPARSEST useful rate - a fix every VF_SEA_MAX_H at sea, the port
        # days, and the reserve? If not, it is time to top up while there is time to.
        try:
            plan_ports = (read_json(DATA / "ports.json", {}) or {}).get("ports") or []
            ends = [datetime.strptime(q[k], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                    + timedelta(days=1) for q in plan_ports for k in ("arrive", "depart")
                    if q.get(k)]
            if ends:
                sea, port = _voyage_days_left(plan_ports, max(ends))
                need = (VF_RESERVE + port * VF_PORT_DAY_COST
                        + sea * (24 / VF_SEA_MAX_H) * VF_ASK_COST)
                if left < need:
                    worry.append(f"{left:.0f} credits left, and the rest of the voyage needs"
                                 f" about {need:.0f} ({sea:.0f} sea days, {port:.0f} port"
                                 f" days) - top up before the crossings")
        except Exception:
            pass
    if days is not None and days < VF_SOON_DAYS:
        worry.append(f"the key expires in {days:.1f} days ({out['expires']})")
    if worry:
        say = " and ".join(worry)
        print(f"  ! VesselFinder: {say}", file=sys.stderr)
        # Told once a day at most, and only while it is true. A balance nobody reads is
        # how the page went quiet for forty-one hours in October.
        if receipt.get("warned_on") != today_iso():
            out["warned_on"] = today_iso()
            notify("The paid position source is running out",
                       (f"@{GH_REPO.split('/')[0]} " if "/" in GH_REPO else "")
                       + f"VesselFinder: {say}.\n\n"
                       "When it runs out the page does not break - it falls back to the "
                       "free sources - but out at sea those can go half a day without a "
                       "word, and the harbour cameras are told when to open by this.",
                       f"VesselFinder: {say}.")
    return out


def _voyage_days_left(plan_ports: list, until) -> tuple[float, float]:
    """(sea days, port days) between now and `until`, from the plan's arrive/depart dates.

    A day is at sea when it falls between leaving one port and arriving at the next,
    and in port between arriving and leaving. The plan is tentative, but its shape - three
    weeks across to the Azores, a fortnight in New York - is what decides the budget.
    """
    start = now_utc()
    sea = port = 0.0

    def span(a, b):
        a, b = max(a, start), min(b, until)
        return max(0.0, (b - a).total_seconds() / 86400)

    def day(s):
        return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)

    prev_depart = None
    for q in plan_ports or []:
        try:
            arrive = day(q["arrive"]) if q.get("arrive") else None
            depart = day(q["depart"]) + timedelta(days=1) if q.get("depart") else None
        except (TypeError, ValueError):
            continue
        if prev_depart and arrive and arrive > prev_depart:
            sea += span(prev_depart, arrive)
        if arrive and depart and depart > arrive:
            port += span(arrive, depart)
        prev_depart = depart or arrive or prev_depart
    return sea, port


def vf_sea_spacing_h(receipt: dict, plan_ports: list) -> tuple[float, str]:
    """How many hours apart to ask at sea, so the credits last to the end and no longer.

    Returns (hours, a line for the log). Falls back to VF_SEA_H when the balance or the
    plan cannot be read - a budget worked out from nothing is not a budget.
    """
    try:
        credits = float(receipt.get("credits"))
    except (TypeError, ValueError):
        return VF_SEA_H, f"no balance on record - every {VF_SEA_H:.1f} h"
    ends = []
    for q in plan_ports or []:
        for k in ("arrive", "depart"):
            if q.get(k):
                try:
                    ends.append(datetime.strptime(q[k], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                                + timedelta(days=1))
                except ValueError:
                    pass
    if not ends:
        return VF_SEA_H, f"no plan to budget against - every {VF_SEA_H:.1f} h"
    until = max(ends)
    exp = _vf_time(str(receipt["expires"])) if receipt.get("expires") else None
    try:
        if exp and parse_iso(exp) < until:
            until = parse_iso(exp)          # nothing is worth saving past the day they lapse
    except Exception:
        pass
    sea, port = _voyage_days_left(plan_ports, until)
    if sea <= 0.25:
        return VF_SEA_MIN_H, f"{credits:.0f} credits and no sea days left in the plan"
    spare = credits - VF_RESERVE - port * VF_PORT_DAY_COST
    if spare <= 0:
        return VF_SEA_POOR_H, (f"{credits:.0f} credits, all needed for {port:.0f} port days"
                               f" and the reserve - every {VF_SEA_POOR_H:.1f} h")
    per_day = spare / VF_ASK_COST / sea
    # Up to VF_SEA_MAX_H as before; past it only because the sum says so, never past a day.
    hours = min(VF_SEA_POOR_H, max(VF_SEA_MIN_H, 24 / per_day))
    return hours, (f"{credits:.0f} credits for {sea:.0f} sea days and {port:.0f} port days"
                   f" left - every {hours:.1f} h at sea")


def merge_paid_fields(held: dict, pt: dict) -> dict:
    """The paid copy of a message the free feed also has: hand over what only it carries.

    8 December 2026: the 08:39 satellite fix came from both, the foundation's copy kept its
    place - with no speed, because the fix before it was seven hours back and too far to
    work one out from - and the 7.3 knots VesselFinder reported was dropped. The page
    showed "- kn". A speed she reported beats none, and beats one worked out by geometry.
    """
    for field in ("nav_status", "destination", "draught_m", "heading_deg", "ais_src"):
        if held.get(field) is None and pt.get(field) is not None:
            held[field] = pt[field]
    if pt.get("sog_kn") is not None and (held.get("sog_kn") is None or held.get("sog_derived")):
        held["sog_kn"] = pt["sog_kn"]
        held["cog_deg"] = pt.get("cog_deg") if pt.get("cog_deg") is not None else held.get("cog_deg")
        held.pop("sog_derived", None)
    return held


def poll_vesselfinder_while_empty(seconds: float, pot: dict, lock, plan_ports: list,
                                  track_points: list, stop) -> None:
    """While the round listens, keep asking VesselFinder - but only while it has nothing.

    6 December 2026: "så lenge vi ikke får en ny posisjon, kan vi spørre mye oftere. Får
    vi posisjon går vi inn i normale intervaller." An empty answer costs nothing, so the
    gate in fetch_from_vesselfinder lets one through every VF_EMPTY_RETRY_MIN after an
    empty answer, and keeps its normal spacing otherwise. This only gives it the chance
    to say so every few minutes instead of once a round. The first position found ends
    it: the receipt then no longer says "nothing new", and the gate goes back to spacing.
    """
    # ...and on the day she is due to sail, for the whole round. The gate keeps its own
    # spacing (VF_DEPART_MIN); this only gives it the chance to be asked more than once a
    # round. 17 December: she left Mindelo at about 14:15 and nothing asked until 14:33.
    try:
        sailing = _sail_expected_today(_ports_in_reach(plan_ports, track_points))
    except Exception:
        sailing = False
    end = time.monotonic() + seconds
    while not stop.wait(VF_EMPTY_RETRY_MIN * 60):
        if time.monotonic() >= end:
            return
        rec = read_json(VF_STATE, {}) or {}
        if not sailing and not (rec.get("nothing_new_utc")
                                and rec["nothing_new_utc"] >= (rec.get("asked_utc") or "")):
            return
        with lock:
            have = [pot[t] for t in sorted(pot)]
        try:
            got = fetch_from_vesselfinder(have, plan_ports, track_points)
        except Exception as exc:
            print(f"  ! VesselFinder poll failed ({type(exc).__name__}: {exc})",
                  file=sys.stderr)
            return
        if got:
            with lock:
                for pt in got:
                    pot.setdefault(pt["seen_utc"], pt)
            if not sailing:
                return


def fetch_from_vesselfinder(have: list, plan_ports: list, track_points: list) -> list:
    """A paid position, but only when the free ones have left the page unable to do its job."""
    if not VF_KEY:
        return []

    # What we already know, which includes a position we have already BOUGHT. The first
    # version counted only what this run's listeners happened to hear, so a fix paid for
    # half an hour ago did not count as knowing where she was - and the job would have
    # bought it again on the next run, and the next.
    stamps = [p["seen_utc"] for p in (have or []) if p.get("seen_utc")]
    stamps += [q["t"] for q in (track_points or []) if q.get("t")]
    receipt = read_json(VF_STATE, {}) or {}
    # How long since anybody actually HEARD her - the last request does not count here.
    try:
        heard_min = (99999 if not stamps else
                     (now_utc() - parse_iso(max(stamps))).total_seconds() / 60)
    except Exception:
        heard_min = 99999
    # The moment of the last REQUEST counts too, not only the last answer. A dead key or
    # a spent balance returns nothing usable, and without this that silence would read as
    # "we know nothing, ask again" every half hour forever.
    if receipt.get("asked_utc"):
        stamps.append(receipt["asked_utc"])
    newest = max(stamps, default=None)
    try:
        quiet_min = 99999 if not newest else (now_utc() - parse_iso(newest)).total_seconds() / 60
    except Exception:
        quiet_min = 99999

    # Where she was last seen, and whether that is anywhere a camera could care about.
    #
    # The newest position ANYBODY has, by its timestamp - not the last thing the free
    # sources happened to hand over this round.
    #
    # On 2 November the receipt read "near": "Funchal" while she was 109 nm from Sevilla
    # and 500 from Madeira. The foundation's feed is a rolling window rather than a live
    # stream, and its newest entry had not moved since 31 October; on a round where the
    # two live streams heard nothing, that frozen window was the whole of `have`, and the
    # gate measured her distance to port from a place she had left a day and a half
    # earlier. Same shape of fault as the weather grid on 1 November, same cure: ask what
    # is newest, not what is last in a list.
    seen = []
    for q in (have or []):
        if q.get("lat") is not None and q.get("seen_utc"):
            seen.append((q["seen_utc"], float(q["lat"]), float(q["lon"])))
    if track_points:
        last = track_points[-1]
        if last.get("lat") is not None and last.get("t"):
            seen.append((last["t"], float(last["lat"]), float(last["lon"])))
    if not seen:
        print("  -> VesselFinder: no position to judge by, leaving it alone")
        return []
    at_utc, _la, _lo = max(seen, key=lambda c: c[0])
    here = (_la, _lo)
    reach = _ports_in_reach(plan_ports, track_points)
    # ...and the lenses that are not in a port at all.
    #
    # VF_NEAR_NM is measured to a port, and Sevilla's port is forty-two miles up the
    # Guadalquivir. The one camera on that river is at the MOUTH, which is the whole
    # reason the club at Sanlucar was asked for permission. Measured to the quay she
    # only came inside fifty miles with thirteen miles still to run to the lens - about
    # two hours - so the four-hour sea cadence covered the approach she was being
    # watched for, and the dot the notice is worked out from could have been four hours
    # and twenty-three miles stale at the moment she passed it.
    #
    # A passage with a camera on it is somewhere she can be approaching, exactly as a
    # port is. The ports keep their own deliberate test in _ports_in_reach; this adds
    # the rest of the lenses.
    passages = [q for q in ((read_json(DATA / "ports.json", {}) or {}).get("passages") or [])
                if q.get("lat") is not None and (q.get("cameras") or [])
                and passage_open(q)]
    reach = reach + passages
    port, off = None, None
    for q in reach:
        d = nm_between(here, (float(q["lat"]), float(q["lon"])))
        if off is None or d < off:
            port, off = q, d
    at_sea = off is None or off > VF_NEAR_NM
    if at_sea:
        sea_h, budget_line = vf_sea_spacing_h(receipt, plan_ports)
        wait_min, state = sea_h * 60, "at sea"
        print(f"  * VesselFinder budget: {budget_line}")
    elif _going_somewhere(track_points):
        wait_min, state = VF_MOVING_MIN, "under way"
    elif _sail_expected_today(reach):
        wait_min, state = VF_DEPART_MIN, "lying still on the day she is due to sail"
    elif _move_expected_today(reach):
        wait_min, state = VF_WATCH_MIN, "lying still on a day she is due to move"
    elif port is not None and any(port is q for q in passages):
        # Lying still off a PASSAGE, which is not a place anybody lies still.
        #
        # Six hours is the right spacing for a ship at a quay for the week. On the night
        # of 2 November it was the wrong spacing by a mile: she came up the Gulf of Cadiz,
        # slowed through the afternoon, and anchored eighteen miles off the mouth of the
        # Guadalquivir at 19:54 with navstat 1 - waiting for the tide and a pilot, as
        # every ship does there. The plan has her due in Sevilla on the 5th, so no move
        # was "expected today", and the gate settled down to asking every six hours.
        #
        # But the whole reason the club at Sanlucar was asked for a camera is the hour she
        # weighs and goes in. A ship anchored off a port has arrived; a ship anchored off
        # a PASSAGE is waiting to go through one, and the going through is the event. An
        # hour costs a credit. Being six hours late costs the thing this was built for.
        wait_min, state = VF_WATCH_MIN, "lying still, waiting to go in"
    else:
        wait_min, state = VF_QUIET_H * 60, "lying still"
    # The floor under everything above. At the reserve, a position a day and no more - in
    # port, near one, under way or not - so the account is still alive the day she is.
    try:
        balance = float(receipt.get("credits"))
    except (TypeError, ValueError):
        balance = None
    # 6 December: asked at 07:36, VesselFinder had nothing newer than three hours - shore
    # or satellite - and the gate then sat out another full budget spacing while the page
    # said "last seen 5 hours ago". An empty answer is a gap in THEIR coverage, usually
    # short, not a position bought - and it cost nothing. So after one, ask again every
    # round until she is heard.
    # What a fix may be aged before satellite pays. On sailing day the ten-minute spacing
    # is about catching her go, and a shore fix twenty minutes old is no reason to spend
    # ten credits on the satellites - so there it is the hour-long watch, as before.
    fresh_enough_min = VF_WATCH_MIN if wait_min == VF_DEPART_MIN else wait_min
    if (at_sea and receipt.get("nothing_new_utc")
            and receipt["nothing_new_utc"] >= (receipt.get("asked_utc") or "")):
        wait_min = min(wait_min, VF_EMPTY_RETRY_MIN)
        state += ", and the last answer had nothing new"
    if balance is not None and balance <= VF_RESERVE and wait_min < VF_SEA_POOR_H * 60:
        wait_min = VF_SEA_POOR_H * 60
        state += f", and the account is down to {balance:.0f} credits"
    if quiet_min < wait_min:
        print(f"  -> VesselFinder: not needed, she is {state} and we last had her"
              f" {quiet_min:.0f} min ago (asking every {wait_min:.0f} min while {state})")
        return []
    if at_sea and port:
        print(f"  * the nearest port is {port['name']}, {off:.0f} nm off - no camera can"
              f" see her, but the map still needs a dot that is less than"
              f" {VF_SEA_H:.0f} hours old")

    # Written BEFORE the request, not after. If this program dies mid-call the credit is
    # spent all the same, and the next run must know that.
    write_json(VF_STATE, dict(receipt, asked_utc=iso(now_utc()),
                              requests=int(receipt.get("requests") or 0) + 1))

    who = f"&mmsi={MMSI}" if VF_BY == "mmsi" else f"&imo={IMO}"
    print(f"  * VesselFinder: nothing newer than {quiet_min:.0f} min and she is {state}"
          f" near {port['name'] if port else 'a port'} - asking")

    # At sea the interval follows the spacing: asked every three hours with interval=240,
    # a position bought last time (three hours old) is still inside it and would be sold
    # to us again. VF_INTERVAL stays the ceiling; near a port it is used as it stands.
    iv = int(VF_INTERVAL) if VF_INTERVAL.isdigit() else 0
    if iv > 0 and at_sea:
        # Exclude what we already have, and nothing newer: the age of the last fix heard.
        iv = max(30, min(iv, int(heard_min) - 1))
    interval = f"&interval={iv}" if iv > 0 else ""
    NOTHING_NEW = "nothing newer than the interval"

    def _try(sat: bool):
        tail = who + ("&sat=1" if sat else "") + interval
        try:
            body = get_json(f"{VF_URL}?userkey={urllib.parse.quote(VF_KEY)}{tail}",
                            timeout=30)
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"
        if body is None:
            return None, "no reply body"
        got = _vf_point(body)
        if got:
            return got, None
        if interval and _vf_nothing_new(body):
            return None, NOTHING_NEW
        return None, str(body)[:200]

    # The shore stations first, at one credit.
    pt, why = _try(False)
    # ...and the satellites only if that brought back nothing, or nothing recent enough
    # to have been worth asking for in the first place.
    if VF_SAT not in ("", "0"):
        too_old = pt is not None and _age_min(pt.get("seen_utc")) >= fresh_enough_min
        if pt is None or too_old:
            print("  * terrestrial gave " + (
                  "nothing newer than the interval" if pt is None and why == NOTHING_NEW
                  else "nothing usable" if pt is None
                  else f"a fix {_age_min(pt['seen_utc']):.0f} min old") + " - asking the"
                  " satellites, which is ten credits if they have something newer")
            sat_pt, sat_why = _try(True)
            if sat_pt is not None:
                pt, why = sat_pt, None
            elif pt is None:
                why = sat_why or why

    if not pt and why == NOTHING_NEW:
        # Nothing heard of her inside the interval, by shore or satellite. Not a fault:
        # the account answered, it simply had nothing we have not already got, and the
        # interval is what stopped us being charged for it again. Carry on; the gate asks
        # again at its usual spacing.
        write_json(VF_STATE, dict(read_json(VF_STATE, {}) or {}, failing=0, last_error=None,
                                  nothing_new_utc=iso(now_utc())))
        print(f"  -> VesselFinder: no position newer than {iv} min"
              f" (interval) - nothing new to buy, carrying on")
        return []
    if not pt:
        # An expired key, a spent balance, a changed shape: all land here. They used to
        # land here QUIETLY - the receipt kept the last good fix, nothing recorded that
        # the last fifty-four answers had been errors, and for forty-one hours the file
        # looked like a source returning stale data rather than an account that had
        # stopped. The receipt carries the failure now, so it cannot look like that again.
        hurt = read_json(VF_STATE, {}) or {}
        runs = int(hurt.get("failing") or 0) + 1
        write_json(VF_STATE, dict(hurt, failing=runs, last_error=why,
                                  last_error_utc=iso(now_utc())))
        shout = (" - THE PAID SOURCE HAS BEEN DEAD FOR %d REQUESTS" % runs) if runs >= 3 else ""
        print(f"  ! VesselFinder: nothing usable in the reply ({why}){shout}",
              file=sys.stderr)
        return []
    write_json(VF_STATE, dict(read_json(VF_STATE, {}) or {},
                              failing=0, last_error=None,
                              fix_utc=pt["seen_utc"], lat=pt["lat"], lon=pt["lon"],
                              sog_kn=pt.get("sog_kn"), nav_status=pt.get("nav_status"),
                              ais_src=pt.get("ais_src"),
                              near=(port["name"] if port else None)))
    print(f"  -> VesselFinder: {pt['lat']}, {pt['lon']} at {pt['seen_utc']}"
          f" ({pt.get('ais_src') or 'source not stated'}, navstat"
          f" {pt.get('nav_status')}, {pt.get('sog_kn')} kn)")
    if pt.get("ais_src") == "SAT":
        # Ten credits rather than one, and worth it: it is only ever returned when it is
        # newer than anything the shore stations have, and we only ask at all once the
        # free sources have gone quiet near a port. Still printed, so the bill can be
        # read back from the log rather than guessed at.
        print("  -> that one was a satellite position: ten credits, not one")
    return [pt]


# How long a navigational status is worth repeating. It is set by hand on the bridge and
# it is not a measurement, but "at anchor" does not go stale in an afternoon the way a
# position does - and where nobody has said anything for half a day, saying nothing is
# the honest answer.
NAV_FRESH_H = float(os.environ.get("NAV_FRESH_H", "12"))


def position_with_status(position: dict, collected: list, track_points: list) -> dict:
    """The position the page reads, with the ship's own word on it where she has given one.

    Three places can hold it, and the newest wins: a fix heard this run, the receipt from
    the last paid request, and the track. The receipt matters because the paid source is
    the only one of ours that carries NAVSTAT at all, and its answer can lose the merge
    above to a free copy of the very same message.
    """
    best, when = None, None
    def offer(status, stamp):
        nonlocal best, when
        if status not in (0, 1, 5, 8) or not stamp:
            return
        try:
            t = parse_iso(stamp)
        except Exception:
            return
        if when is None or t > when:
            best, when = status, t

    for fix in collected or []:
        offer(fix.get("nav_status"), fix.get("seen_utc"))
    receipt = read_json(VF_STATE, {}) or {}
    offer(receipt.get("nav_status"), receipt.get("fix_utc"))
    for q in reversed(track_points or []):
        if q.get("ns") is not None:
            offer(q.get("ns"), q.get("t"))
            break

    if best is None or when is None:
        return position
    if (now_utc() - when).total_seconds() / 3600 > NAV_FRESH_H:
        return position
    return dict(position, nav_status=best, nav_status_utc=iso(when))


# ------------------------------------------------------------- telling him she has moved
#
# "Can we have a message when she leaves the anchorage and goes in?" - 22 October. The
# honest answer that morning was no, and not because sending a message is hard: the job
# would not have KNOWN for up to six hours. That part is fixed - the paid source watches
# hourly on the days the plan has her moving, and the ship broadcasts her own status, so
# "lying still" and "under way" are facts here rather than a guess from a radius.
#
# The event is deliberately the small one. Not "she has sailed for Sevilla": that is a
# claim about intent, and she may only be shifting berth or laying out a second anchor.
# Just - she was not moving at Funchal, and now she is. And its mirror: she was moving,
# and now she has stopped. Those two cover an arrival and a departure at every port of
# the voyage, and neither of them can be wrong about where she is.
MOVES = DATA / "moves.json"
MOVE_NM = 12.0          # near enough a port that the movement is ABOUT that port
MOVE_KN = 1.0           # ...and this is under way
MOVE_QUIET_KN = 0.5     # ...and this, with nothing else said, is stopped
# A speed on its own is not movement. AIS speeds wobble, a ship at anchor sheers about on
# the tide, and the fix off Funchal on 20 October read 0.4 knots on a ship that had not
# shifted a cable's length in six days. So a departure has to SHOW as well as say: she
# must have got this far from where she was last seen lying still before anyone's phone
# goes off at six in the morning.
MOVE_AWAY_NM = 0.3
# A place she passes rather than calls at, when it does not say how far it can see.
MOVE_PASS_NM = 5.0
# How much warning is worth having, in minutes.
#
# The first version told him she WAS passing somewhere. That is a report, and a report is
# the wrong shape for a camera: she crosses the mouth of the Guadalquivir in about a
# quarter of an hour, so a message sent as she enters the frame - however fast - arrives
# while he is still unlocking the phone. Shaving the pipeline from thirty minutes to five
# does not fix that. Only lead time does.
#
# An hour at five knots is five miles of warning. It is enough to put the kettle on, and
# it makes the job's own slowness stop mattering: twenty minutes of lag inside an hour of
# notice is still forty minutes of notice.
MOVE_LEAD_MIN = 60.0
# ...and how far out to bother doing the arithmetic. Twenty miles is an hour at twenty
# knots, which she has never done and never will.
MOVE_LEAD_NM = 20.0
# Below this there is no honest arrival time to give.
MOVE_LEAD_KN = 0.5
# Whether the message actually reaches his phone cannot be tested by opening an issue by
# hand: GitHub does not notify you about your own doing, so one he creates himself proves
# nothing at all. It has to be the bot that creates it, through this code, with this
# token, assigning him - which is what "notice: yes" on a run started by hand does, and
# the only thing it does. The chain never passes it on.
MOVE_TEST = os.environ.get("MOVE_TEST", "").strip().lower() in ("yes", "true", "1")

GH_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GH_REPO = os.environ.get("GITHUB_REPOSITORY", "").strip()
GH_API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
PAGE_URL = os.environ.get("PAGE_URL", "https://christergronvold-cmd.github.io/Sorlandet/")
# A push reaches a phone that has the page shut, which an e-mail does not reliably do:
# the test on 26 October arrived as mail, and mail is exactly the thing that may not
# wake you at twenty to seven on a Saturday - which is the sort of hour a ship sails.
#
# There is no server behind this page, so the two halves of web push are split. The
# signing and sending is here, in the job that already knows when she has moved. The
# keeping of subscriptions is, for now, a repository secret with one phone in it. That
# is honest for one person and no use at all for seventy-two, and the second half is the
# next piece of work - but the sending will already have been proved by then.
PUSH_SUBS = os.environ.get("PUSH_SUBSCRIPTIONS", "").strip()
VAPID_PRIVATE = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
# Who is sending. It has to be a mailto: and nothing else - the spec allows an https URL
# and py_vapid does not, which is how the first real attempt died:
#
#   VapidException: Missing 'sub' from claims. 'sub' is your admin email as a mailto: link
#
# said about a claim that was present and was a perfectly good https URL. The page would
# have been a nicer answer than an address; it is not on offer.
#
# GitHub's noreply address is a real mailbox and belongs to the account that owns this
# repository, so it reaches a person without putting a personal address in a public file.
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "") or (
    f"mailto:{GH_REPO.split('/')[0]}@users.noreply.github.com" if "/" in GH_REPO
    else "mailto:nobody@example.invalid")


def vapid_key(raw: str) -> str:
    """Hand py_vapid a key in a shape it will actually read.

    It takes a PEM FILE, or a base64url DER string. It does not take the PEM TEXT - which
    is exactly what a person copies out of a .pem and pastes into a repository secret,
    because a secret cannot be a file. The error for that is "Could not deserialize key
    data. The data may be in an incorrect format", which names everything except the one
    thing that is wrong.

    So both are accepted here and the conversion happens once, in the only place that
    knows what the string is for.
    """
    if "-----BEGIN" not in raw:
        return raw
    from cryptography.hazmat.primitives import serialization
    key = serialization.load_pem_private_key(raw.encode("utf-8"), password=None)
    der = key.private_bytes(serialization.Encoding.DER,
                            serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    return base64.urlsafe_b64encode(der).rstrip(b"=").decode("ascii")


def send_push(title: str, line: str) -> int:
    """Push to every device that has asked for it. Returns how many were reached."""
    if not PUSH_SUBS or not VAPID_PRIVATE:
        return 0
    try:
        subs = json.loads(PUSH_SUBS)
    except ValueError:
        print("  ! PUSH_SUBSCRIPTIONS is not JSON - no push sent", file=sys.stderr)
        return 0
    if isinstance(subs, dict):
        subs = [subs]
    try:
        from pywebpush import webpush
    except ImportError:
        print("  ! pywebpush is not installed - no push sent", file=sys.stderr)
        return 0
    try:
        key = vapid_key(VAPID_PRIVATE)
    except Exception as exc:
        print(f"  ! VAPID_PRIVATE_KEY could not be read ({type(exc).__name__}) - no push"
              f" sent. It wants the PEM text or a base64url DER string.", file=sys.stderr)
        return 0
    payload = json.dumps({"title": title, "body": line, "url": PAGE_URL})
    sent = 0
    for sub in subs:
        try:
            webpush(subscription_info=sub, data=payload, vapid_private_key=key,
                    vapid_claims={"sub": VAPID_SUBJECT})
            sent += 1
        except Exception as exc:
            # Never the endpoint itself in a log: it is the capability to push to that
            # phone, and the logs of this repository are public.
            code = getattr(getattr(exc, "response", None), "status_code", None)
            # The message as well as the class. "VapidException" on its own took an
            # afternoon to turn into "the sub claim has to be a mailto:".
            print(f"  ! push to one device failed ({code or type(exc).__name__}: "
                  f"{str(exc)[:120]})"
                  + (" - that subscription is dead and should be taken out"
                     if code in (404, 410) else ""), file=sys.stderr)
    if sent:
        print(f"  -> pushed to {sent} device(s)")
    return sent


def _moving_now(position: dict) -> bool | None:
    """Under way, stopped, or she is not saying. None is a real answer and must stay one."""
    status = position.get("nav_status")
    try:
        sog = None if position.get("sog_kn") is None else float(position["sog_kn"])
    except (TypeError, ValueError):
        sog = None
    if status in NAV_STOPPED and (sog is None or sog < MOVE_KN):
        return False
    if sog is None:
        return None
    if sog >= MOVE_KN:
        return True
    if sog < MOVE_QUIET_KN or status in NAV_STOPPED:
        return False
    return None             # between the two, with nothing said: not an answer


def _age_min(seen: str | None) -> float:
    """How many minutes old a timestamp is. Enormous when it cannot be read at all."""
    try:
        return (now_utc() - parse_iso(seen)).total_seconds() / 60
    except Exception:
        return 99999.0


def _has_shifted(state: dict, here: tuple) -> bool | None:
    """Has she left the spot we were holding her at? None when there is no spot.

    The fix that caught her leaving Funchal on 28 October carried no speed and no status
    - the foundation's feed sends bare positions, and it was the only thing anybody had
    heard in sixteen hours. _moving_now looked at it, found nothing stated, and said so.
    Which was right about the MESSAGE and wrong about the ship: she was half a mile from
    a berth she had not moved off in six days.

    A position is evidence. "She has not said" is not the same as "nothing is known", and
    treating them as the same is what kept the phone quiet on the one morning it was
    built for.
    """
    if state.get("state") != "still":
        return None
    try:
        was = (float(state["lat"]), float(state["lon"]))
    except (KeyError, TypeError, ValueError):
        return None
    return nm_between(here, was) >= MOVE_AWAY_NM


def _closing_on(position: dict, track_points: list, here: tuple, there: tuple):
    """How fast the distance to a point is shrinking, in knots. Negative is opening.

    Her reported speed and course when she gives them; her own track when she does not,
    which is most of the time out here - the foundation's feed sends bare positions.
    """
    sog, cog = position.get("sog_kn"), position.get("cog_deg")
    if sog is not None and cog is not None:
        try:
            brg = bearing(here, there)
            return float(sog) * math.cos(math.radians((brg - float(cog) + 540) % 360 - 180))
        except (TypeError, ValueError):
            pass
    return closing_made_good(track_points, there)


def _site_name(site: dict) -> str:
    """What to call a place in one line on a lock screen."""
    place = (site.get("place") or "").split(",")[0].strip()
    return site.get("short") or place or site.get("name") or "somewhere"


def _watched_sites(plan: dict) -> list:
    """Everywhere with a camera that she can be approaching: the passages and the ports.

    A port's arrival and departure have their own messages below, and they are about the
    ship. This is about the lens: the hour before she is in front of one is the hour that
    is worth telling anybody about, and it is the same hour whether the lens is on a quay
    in Sevilla or on a clubhouse at the mouth of the river fifty miles below it.
    """
    out = []
    for q in ((plan or {}).get("passages") or []) + ((plan or {}).get("ports") or []):
        if q.get("lat") is not None and (q.get("cameras") or []) and passage_open(q):
            out.append(q)
    return out


def move_event(before: dict, position: dict, plan: dict,
               track_points: list) -> tuple[dict, dict | None]:
    """What she is doing, and whether it is news. Pure - the caller owns the file."""
    state = dict(before or {})
    plan_ports = (plan or {}).get("ports") or []
    lat, lon = position.get("lat"), position.get("lon")
    if lat is None or lon is None:
        return state, None
    here = (float(lat), float(lon))
    moving = _moving_now(position)
    if moving is None:
        # She has not said. The position can still answer, if we were holding her
        # somewhere to compare it against.
        moving = _has_shifted(state, here)
    if moving is None:
        return state, None

    # First, the hour BEFORE she is in front of a camera.
    #
    # The club's camera at the mouth of the Guadalquivir is fifty miles below the quay in
    # Sevilla, so by the port test further down a ship turning in over the bar at Sanlúcar
    # is simply at sea. That was the first bug here. The second was subtler: the message
    # said she WAS passing, and she is in that frame for a quarter of an hour.
    #
    # So this is a forecast, not a report. The nearest camera she is closing on, and how
    # long until she is there. One message per place per approach - the name is kept until
    # she is out of the band entirely, so a ship standing fifty miles up a river does not
    # announce the same camera every half hour.
    site, gap, eta = None, None, None
    for q in _watched_sites(plan):
        there = (float(q["lat"]), float(q["lon"]))
        d = nm_between(here, there)
        if d > float(q.get("see_nm") or MOVE_PASS_NM) + MOVE_LEAD_NM:
            continue
        if gap is None or d < gap:
            closing = _closing_on(position, track_points, here, there)
            site, gap = q, d
            eta = (d / closing) * 60 if closing and closing >= MOVE_LEAD_KN else None
    if site is None:
        state.pop("past", None)
    elif state.get("past") != site["name"] and moving and eta is not None \
            and eta <= MOVE_LEAD_MIN:
        state["past"] = site["name"]
        # The nearest lenses to the place, not the first two in the file. Funchal's list
        # is ordered from the far side of the island inwards, so naming the head of it
        # offered her "Porto Moniz, Paul do Mar, Calheta" for a ship a mile off the
        # waterfront - three cameras eighteen miles away on the other coast.
        at = (float(site["lat"]), float(site["lon"]))
        named = [c for c in (site.get("cameras") or []) if c.get("name")]
        placed = [c for c in named if c.get("lat") is not None]
        order = sorted(placed, key=lambda c: nm_between(at, (float(c["lat"]),
                                                             float(c["lon"])))) or named
        cams = [c["name"] for c in order[:2]]
        return state, {"kind": "coming", "port": site["name"], "place": site.get("place"),
                       "short": _site_name(site), "cameras": cams,
                       "more": max(0, len(named) - len(cams)),
                       "mins_out": int(round(eta / 5.0) * 5) or 5,
                       "off_nm": round(gap, 2), "sog_kn": position.get("sog_kn"),
                       "nav_status": position.get("nav_status"),
                       "seen_utc": position.get("seen_utc"),
                       "lat": here[0], "lon": here[1]}

    # Which port this is about: the nearest of the one she is lying at, the one she is
    # bound for, and the one she has just left. Measured to the harbour, not to a camera -
    # this is a message about a ship arriving somewhere, not about a lens.
    port, off = None, None
    for q in _ports_in_reach(plan_ports, track_points):
        d = nm_between(here, (float(q["lat"]), float(q["lon"])))
        if off is None or d < off:
            port, off = q, d
    if port is None or off > MOVE_NM:
        # Out at sea. Keep the state current, so that coming in later reads as a change
        # rather than a repeat, but there is nothing here worth anybody's attention.
        state.update(state="sea", at=None, lat=here[0], lon=here[1],
                     since=position.get("seen_utc"))
        return state, None

    was, at = state.get("state"), state.get("at")
    now = "underway" if moving else "still"
    if was == now and at == port["name"]:
        return state, None

    if now == "underway" and was == "still":
        try:
            shifted = nm_between(here, (float(state["lat"]), float(state["lon"])))
        except (KeyError, TypeError, ValueError):
            shifted = MOVE_AWAY_NM
        if shifted < MOVE_AWAY_NM:
            return state, None          # the needle moved; the ship did not

    state.update(state=now, at=port["name"], lat=here[0], lon=here[1],
                 since=position.get("seen_utc"))
    if was is None:
        return state, None              # the first time this ever runs, everything is new
    if was == "sea" and now == "underway":
        return state, None              # still approaching; the arrival is the news

    return state, {"kind": now, "port": port["name"], "off_nm": round(off, 2),
                   "sog_kn": position.get("sog_kn"),
                   "nav_status": position.get("nav_status"),
                   "seen_utc": position.get("seen_utc"),
                   "lat": here[0], "lon": here[1]}


def move_words(ev: dict) -> tuple[str, str, str]:
    """The message: a title, the long form for an issue, and one line for a lock screen."""
    port, off, sog = ev["port"], ev["off_nm"], ev.get("sog_kn")
    pace = f"{float(sog):.1f} knots" if sog is not None else "making way"
    where = f"{off:.1f} nm from the harbour" if off >= 0.1 else "at the harbour"
    if ev["kind"] == "coming":
        mins = ev.get("mins_out")
        title = f"{SHIP_NAME} is about {mins} minutes from {ev.get('short') or port}"
        seen = ev.get("cameras") or []
        more = ev.get("more") or 0
        lens = (f" The camera there is {seen[0]}" if len(seen) == 1
                else f" Nearest cameras: {' and '.join(seen)}" if seen else "")
        if lens:
            lens += (f", and {more} more." if more else ".")
        first = (f"She is {off:.1f} nm out and {pace} — about {mins} minutes from"
                 f" {ev.get('place') or port}.{lens}")
    elif ev["kind"] == "underway":
        title = f"{SHIP_NAME} is under way at {port}"
        first = (f"She was lying still at {port} and is now moving - {pace}, {where}.")
    else:
        title = f"{SHIP_NAME} has arrived at {port}"
        said = {1: f"at anchor off {port}", 5: f"moored in {port}"}.get(
            ev.get("nav_status"), f"stopped at {port}")
        first = f"She has stopped, {said}, {where}."
    owner = GH_REPO.split("/")[0] if "/" in GH_REPO else ""
    body = "\n".join(x for x in [
        f"@{owner}" if owner else "",
        "",
        first,
        "",
        f"- Position {ev['lat']:.5f}, {ev['lon']:.5f}",
        f"- Heard {ev.get('seen_utc') or 'at an unknown time'}",
        f"- Navigational status {ev.get('nav_status')}"
        f" - {NAV_WORDS.get(ev.get('nav_status'), 'not one of the four we read')}"
        if ev.get("nav_status") is not None else
        "- She did not state a navigational status; this is from her speed and her track",
        "",
        f"[Open the page]({PAGE_URL})",
        "",
        "_Opened by the tracking job. Close it; it is a notification, not a task._",
    ])
    return title, body, first


def open_issue(title: str, body: str) -> bool:
    """Tell him. A GitHub issue, because it needs no service nobody is already running.

    One notification per event, not two. The first version both ASSIGNED the issue to him
    and named him in the first line, and GitHub treats those as two separate reasons to
    write to you: the test on 26 October arrived as two mails a second apart, one saying
    "Assigned #1 to @christergronvold-cmd" and one carrying the actual message. Over
    thirteen ports that is a hundred mails where fifty will do, and the half of them that
    say nothing are the half that teach you to stop reading the other half.

    The mention is the one kept, because it is the one with the message in it.
    """
    if not GH_TOKEN or "/" not in GH_REPO:
        print("  -> no GitHub token or repository here - not opening an issue")
        return False
    payload = json.dumps({"title": title, "body": body}).encode("utf-8")
    req = urllib.request.Request(
        f"{GH_API}/repos/{GH_REPO}/issues", data=payload,
        headers={"Authorization": f"Bearer {GH_TOKEN}",
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "Content-Type": "application/json",
                 "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30,
                                    context=ssl.create_default_context()) as r:
            made = json.loads(r.read().decode("utf-8"))
        print(f"  -> told him: issue #{made.get('number')} - {title}")
        return True
    except Exception as exc:
        print(f"  ! could not open the issue ({type(exc).__name__}: {exc}) - keeping it"
              f" to try again next run", file=sys.stderr)
        return False


def notify(title: str, body: str, line: str) -> bool:
    """The app first; a GitHub issue (which GitHub also mails) only if the app was not reached.

    6 December 2026: "Den sender meg melding i appen pluss en mail fra github. Jeg trenger
    ikke mailen. det holder med app." The issue stays as the fallback, so a dead push
    subscription still cannot swallow a departure.
    """
    if send_push(title, line) > 0:
        return True
    print("  * the app was not reached - falling back to a GitHub issue")
    return open_issue(title, body)


def tell_him_she_declared(voyage: dict, plan: dict, track_points: list) -> None:
    """The one departure signal that arrives BEFORE she goes.

    AIS message 5 is the voyage record a mate types on the bridge, and changing it is the
    first thing anyone does once the next passage is settled. On 27 October at 16:45 hers
    went from PT FNC to ES SVQ. She sailed the following morning.

    That was seventeen hours of warning, and it was sitting in latest.json the whole
    time, unread. It was also - and this is the part that matters - the LAST thing anyone
    heard from her. Between that message and a bare position at 09:26 the next day there
    was nothing at all: aisstream heard nothing, and the paid source was asked
    thirty-five times and handed back the same stale fix every time. At a port with the
    coverage Funchal has, the ship saying where she is going next may be the only thing
    that gets through.

    It is not the hour she slips her lines and it must never pretend to be. It says a
    passage has been decided, which is a different and earlier thing.
    """
    said = " ".join(str((voyage or {}).get("destination") or "").split()).upper()
    if len(said.replace(" ", "")) < 3:
        return                                  # blank, or someone leaning on a key
    state = read_json(MOVES, {}) or {}
    before = state.get("declared")
    if before and "".join(before.split()) == "".join(said.split()):
        return                                  # the same thing, spelled differently
    if before == said:
        return

    if before is None:
        # The first look. Learn it and say nothing, the same as every other first look
        # here - otherwise the first run after a deploy announces a week-old decision.
        state["declared"] = said
        state["declared_utc"] = (voyage or {}).get("heard_utc")
        write_json(MOVES, state)
        return

    port = next_port((plan or {}).get("ports") or [], track_points)
    heard = (voyage or {}).get("heard_utc")
    title = f"{SHIP_NAME} has declared for {said}"
    line = (f"The bridge has changed her destination from {before} to {said}."
            f" That is done before sailing, not after.")
    owner = GH_REPO.split("/")[0] if "/" in GH_REPO else ""
    body = "\n".join(x for x in [
        f"@{owner}" if owner else "",
        "",
        line,
        "",
        f"- Was {before}, now {said}",
        f"- Heard {heard or 'at an unknown time'}",
        f"- Next port in the plan: {port['name']}" if port else "",
        "",
        "This is not a departure. It is the bridge writing down where she is going next,"
        " which usually happens the evening before - and at a port where nobody can hear"
        " her AIS it may be the only warning there is.",
        "",
        f"[Open the page]({PAGE_URL})",
        "",
        "_Opened by the tracking job. Close it; it is a notification, not a task._",
    ])
    reached = notify(title, body, line)
    if reached:
        state["declared"] = said
        state["declared_utc"] = heard
        write_json(MOVES, state)
    else:
        print("  ! the declaration could not be sent - leaving it to try again",
              file=sys.stderr)


# Every destination the bridge has typed in, oldest first, for the ship's log on the page.
#
# 4 December 2026: she declared for Mindelo at 10:38 UTC, the job noticed and mailed
# Christer - and the ship's log on the page still ended at "Arrived Las Palmas" on 18
# November. The notice went to one person; the page said nothing to the families. The
# declaration is the first word of the next passage, and it belongs in the log.
#
# The history before this existed is taken from the notices the job opened at the time;
# their times are when the notice went out, a few minutes after she was heard.
DECLARED_SEED = [
    {"t": "2026-11-12T03:53:33Z", "said": "ES LPA"},
    {"t": "2026-11-13T08:35:24Z", "said": "ES SVQ"},
    {"t": "2026-11-13T10:34:47Z", "said": "ES LPA"},
    {"t": "2026-12-04T10:38:17Z", "said": "CV MIN"},
]


def declared_log(voyage: dict) -> list:
    """The destinations she has declared, each once, with when it was first heard."""
    log = list(voyage.get("log") or DECLARED_SEED)
    said = " ".join(str(voyage.get("destination") or "").split()).upper()
    last = log[-1]["said"] if log else None
    if len(said.replace(" ", "")) >= 3 and (
            not last or "".join(said.split()) != "".join(last.split())):
        log.append({"t": voyage.get("heard_utc") or iso(now_utc()), "said": said})
    return log[-40:]


def live_watch(plan: dict, track_points: list):
    """A watcher to hand the listener, so a notice goes out the minute she is heard.

    Throttled to once a minute: she transmits every few seconds under way, and there is
    no sense reading and writing the state file at that rate to be told the same thing.
    A minute is far below the hour of warning the notice is built to give.
    """
    last = [0.0]

    def watch(fix: dict) -> None:
        if time.monotonic() - last[0] < 60:
            return
        last[0] = time.monotonic()
        tell_him_she_moved(fix, plan, track_points)

    return watch


def test_notice(position: dict | None = None) -> bool:
    """One message that means nothing, so that the one that means something is trusted.

    Whether a notice reaches his phone cannot be settled by opening an issue by hand:
    GitHub does not notify you about your own doing, so one he creates himself proves
    nothing. It has to be the bot, through this code, with this token, assigned the same
    way - which is all this does.
    """
    where = position or (read_json(LATEST, {}) or {}).get("position") or {}
    return notify(
        f"{SHIP_NAME}: test of the move notice",
        "\n".join([
            f"@{GH_REPO.split('/')[0]}" if "/" in GH_REPO else "",
            "",
            "This is the test. Nothing has happened to the ship.",
            "",
            "It was sent by the job, from the same code and the same token as the real"
            " thing, and assigned to you the same way - so if this reached your phone,"
            " the real one will too.",
            "",
            f"She was last heard at {where.get('seen_utc') or 'an unknown time'},"
            f" {where.get('lat')}, {where.get('lon')}.",
            "",
            f"[Open the page]({PAGE_URL})",
            "",
            "_Close it. The next one will mean something._",
        ]),
        "This is the test. Nothing has happened to the ship - if this reached your"
        " phone, the real notice will too.")


def tell_him_she_moved(position: dict, plan: dict, track_points: list) -> None:
    """Work out whether anything happened, and if it did, send it.

    A message that failed to send is kept and tried again. A newer event replaces an
    older unsent one rather than queueing behind it: by the time GitHub comes back,
    "she is under way at Funchal" about a ship that has since tied up in Sevilla is
    worse than silence.
    """
    if MOVE_TEST:
        test_notice(position)

    before = read_json(MOVES, {}) or {}
    state, event = move_event(before, position, plan, track_points)
    pending = event or before.get("pending")
    state["pending"] = pending
    if pending:
        title, body, line = move_words(pending)
        # Both channels, and the notice counts as delivered if either got through. A
        # second copy of a message is a nuisance; a lost one is the whole point missed.
        reached = notify(title, body, line)
        if reached:
            told = (before.get("told") or [])[-9:]
            told.append({"t": iso(now_utc()), "kind": pending["kind"],
                         "port": pending["port"], "title": title})
            state["told"] = told
            state["pending"] = None
    write_json(MOVES, state)


def demo_position() -> dict:
    """Sample position mid-Atlantic, so the page can be shown without a key."""
    return {
        "lat": 38.9,
        "lon": -32.4,
        "sog_kn": 6.4,
        "cog_deg": 71.5,
        "heading_deg": 74,
        "nav_status": 8,
        "seen_utc": iso(now_utc() - timedelta(hours=3)),
        "source": "demo",
        "destination": "PONTA DELGADA",
    }


# ------------------------------------------------------------------- weather


def fetch_weather(lat: float, lon: float) -> dict:
    """Sea and land weather for the position. Degrades gracefully if one is down."""
    weather: dict = {"fetched_utc": iso(now_utc())}

    marine = get_json(
        "https://marine-api.open-meteo.com/v1/marine?"
        + urllib.parse.urlencode(
            {
                "latitude": f"{lat:.4f}",
                "longitude": f"{lon:.4f}",
                "current": "wave_height,wave_direction,wave_period,swell_wave_height,"
                "swell_wave_period,wind_wave_height,sea_surface_temperature",
                "hourly": "wave_height",
                "forecast_days": "3",
                "timezone": "UTC",
            }
        )
    )
    if marine and isinstance(marine.get("current"), dict):
        cur = marine["current"]
        weather["sea"] = {
            "wave_height_m": cur.get("wave_height"),
            "wave_direction_deg": cur.get("wave_direction"),
            "wave_period_s": cur.get("wave_period"),
            "swell_height_m": cur.get("swell_wave_height"),
            "swell_period_s": cur.get("swell_wave_period"),
            "wind_wave_height_m": cur.get("wind_wave_height"),
            "sea_temp_c": cur.get("sea_surface_temperature"),
            "time_utc": cur.get("time"),
        }

    air = get_json(
        "https://api.open-meteo.com/v1/forecast?"
        + urllib.parse.urlencode(
            {
                "latitude": f"{lat:.4f}",
                "longitude": f"{lon:.4f}",
                "current": "temperature_2m,apparent_temperature,wind_speed_10m,"
                "wind_direction_10m,wind_gusts_10m,pressure_msl,cloud_cover,"
                "precipitation,weather_code",
                "wind_speed_unit": "ms",
                "forecast_days": "1",
                "timezone": "UTC",
            }
        )
    )
    if air and isinstance(air.get("current"), dict) and \
            air["current"].get("wind_speed_10m") is not None:
        cur = air["current"]
        weather["air"] = {
            "temp_c": cur.get("temperature_2m"),
            "feels_c": cur.get("apparent_temperature"),
            "wind_ms": cur.get("wind_speed_10m"),
            "gust_ms": cur.get("wind_gusts_10m"),
            "wind_direction_deg": cur.get("wind_direction_10m"),
            "pressure_hpa": cur.get("pressure_msl"),
            "cloud_pct": cur.get("cloud_cover"),
            "precip_mm": cur.get("precipitation"),
            "weather_code": cur.get("weather_code"),
            "time_utc": cur.get("time"),
            "source": "open-meteo",
            "fetched_utc": weather["fetched_utc"],
        }
        print("  -> weather where she is: air from open-meteo")
    else:
        print("  ! open-meteo gave no air weather where she is - asking met.no instead")
        got = metno_air(lat, lon)
        if got:
            weather["air"] = got

    return weather


def metno_air(lat: float, lon: float) -> dict | None:
    """The air where she is, from met.no, in the fields fetch_weather writes.

    met.no's compact product has no feels-like temperature and no gusts; those stay None
    and the card shows a dash for them. The hour is the current one, or met.no's first
    if its series has not reached the current hour yet.
    """
    tally = _metno_tally()
    hours = metno_point(_snap(lat, METNO_AHEAD_SNAP), _snap(lon, METNO_AHEAD_SNAP), tally)
    stamp = now_utc().strftime("%Y-%m-%dT%H:00")
    v = metno_at(hours, stamp) if hours else None
    if not v and hours:
        first = min(hours)
        if (_stamp_dt(first) - _stamp_dt(stamp)).total_seconds() <= 3600:
            stamp, v = first, dict(hours[first])
    if not v or v.get("wind_ms") is None:
        print(f"  ! met.no gave no air weather where she is either; {_tally_words(tally)}")
        return None
    print(f"  -> weather where she is: air from met.no; {_tally_words(tally)}")
    return {
        "temp_c": v.get("temp_c"), "feels_c": None,
        "wind_ms": v.get("wind_ms"), "gust_ms": v.get("gust_ms"),
        "wind_direction_deg": None if v.get("wind_dir") is None else round(v["wind_dir"]),
        "pressure_hpa": v.get("pressure_hpa"), "cloud_pct": v.get("cloud_pct"),
        "precip_mm": v.get("precip_mm"), "weather_code": v.get("weather_code"),
        "time_utc": stamp, "source": "met.no", "fetched_utc": iso(now_utc()),
    }


def settle_weather(weather: dict, previous: dict | None) -> dict:
    """What goes into latest.json when a source has failed.

    No sea and no air at all: the previous reading, marked stale, as before. Air missing
    on its own - Open-Meteo's forecast host and met.no both down while the marine host
    answers, as on 13 November - holds the previous air for up to FORECAST_HOLD_H,
    dated by when it was really fetched and marked held, so the page can say how old it
    is. Past that the card shows dashes rather than an afternoon's wind as if it were now.
    """
    earlier = ((previous or {}).get("weather") or {})
    if not weather.get("sea") and not weather.get("air") and earlier:
        weather = {**earlier, "stale": True}
        weather.pop("air", None)                 # decided below, with the same age limit
        print("  -> no weather data, keeping the previous reading")
    if weather.get("air"):
        return weather
    old = earlier.get("air") or {}
    when = old.get("fetched_utc") or earlier.get("fetched_utc")
    try:
        age_h = (now_utc() - parse_iso(when)).total_seconds() / 3600
    except Exception:
        age_h = None
    if old.get("wind_ms") is not None and age_h is not None and age_h <= FORECAST_HOLD_H:
        weather["air"] = {**old, "held": True, "fetched_utc": when}
        print(f"  ! no air weather from any source - holding the reading from {when} "
              f"({age_h:.1f} h old)")
    elif old:
        print("  ! no air weather from any source, and the last reading is too old to hold")
    return weather



# --------------------------------------------------------- wind and wave grids


# The page used to thicken this grid in the browser: every reader's map fetched its own
# lattice from Open-Meteo for whatever was on screen. Ninety locations, four variables and
# five days per fetch, on every pan and on every five-minute refresh, from every open tab -
# and on 30 August it spent the whole daily allowance and came back 429 for the rest of the
# day. The wind simply vanished off the map.
#
# One fetch here serves all seventy-two families instead. So this grid is now dense
# enough to be the only one: 9 x 9 over 300 nm is a point every 37 miles, which is what the
# map shows when it is looking at her.
GRID_CELLS = int(os.environ.get("GRID_CELLS", "9"))        # 9 x 9 points
GRID_SPAN_NM = float(os.environ.get("GRID_SPAN_NM", "300"))  # box side in nautical miles

# ...and it is not refetched every round. A forecast is reissued every few hours, and she
# makes 40 nm in seven of them; asking every 29 minutes buys nothing and costs eighty-one
# locations a time. Refetch when the file is old, or when she has sailed out of the middle
# of it - whichever comes first.
GRID_MAX_AGE_MIN = float(os.environ.get("GRID_MAX_AGE_MIN", "75"))
GRID_MOVE_NM = float(os.environ.get("GRID_MOVE_NM", "40"))
GRID_HOURS = int(os.environ.get("GRID_HOURS", "72"))       # how far ahead
GRID_STEP = int(os.environ.get("GRID_STEP", "1"))          # hours between steps


def grid_around(lat: float, lon: float) -> tuple[list[str], list[str]]:
    """A grid that is the same size in nautical miles wherever the ship is.

    One degree of latitude is always 60 nm, but a degree of longitude shrinks by
    cos(latitude), so the longitude span is widened to match.
    """
    n = max(2, GRID_CELLS)
    half_lat = (GRID_SPAN_NM / 2) / 60
    cos_lat = max(0.15, math.cos(math.radians(lat)))       # guard near the poles
    half_lon = min(60.0, (GRID_SPAN_NM / 2) / (60 * cos_lat))

    lats, lons = [], []
    for i in range(n):
        for j in range(n):
            gl = max(-89.0, min(89.0, lat - half_lat + 2 * half_lat * i / (n - 1)))
            go = (lon - half_lon + 2 * half_lon * j / (n - 1) + 180) % 360 - 180
            lats.append(f"{gl:.3f}")
            lons.append(f"{go:.3f}")
    print(f"  grid: {n}x{n} over {GRID_SPAN_NM:.0f} x {GRID_SPAN_NM:.0f} nm "
          f"({2*half_lat:.1f}° lat x {2*half_lon:.1f}° lon at {lat:.1f}°)")
    return lats, lons


def _time_index(all_times: list[str]) -> tuple[list[int], list[str]]:
    """Time steps for the grid: WAKE_HOURS behind us as well as GRID_HOURS ahead.

    The slider on the page runs across the whole span, so the same arrows that show the
    forecast can be wound back to the weather she actually sailed through.
    """
    back_hour = (now_utc() - timedelta(hours=WAKE_HOURS)).strftime("%Y-%m-%dT%H:00")
    try:
        first = next(k for k, t in enumerate(all_times) if t >= back_hour)
    except StopIteration:
        first = 0
    span = WAKE_HOURS + GRID_HOURS
    idx = list(range(first, min(len(all_times), first + span + 1), GRID_STEP))
    return idx, [all_times[k] for k in idx]


def _series(values: list, idx: list[int], nd: int | None) -> list:
    out = []
    for k in idx:
        v = values[k] if k < len(values) and values[k] is not None else None
        out.append(v if v is None else (int(v) if nd is None else round(v, nd)))
    return out


def _grid_still_good(path, lat: float, lon: float) -> str | None:
    """Why the grid on disk does not need replacing, or None if it does.

    Age and distance, nothing else. If the file is unreadable or has no centre - which is
    every file written before this existed - it is refetched, once.
    """
    try:
        old = read_json(path, None)
        if not old or not old.get("cells"):
            return None
        centre = old.get("centre")
        if not centre:
            return None
        age_min = (now_utc() - parse_iso(old["generated_utc"])).total_seconds() / 60
        moved = nm_between((float(centre[0]), float(centre[1])), (lat, lon))
        if age_min >= GRID_MAX_AGE_MIN or moved >= GRID_MOVE_NM:
            return None
        return (f"is {age_min:.0f} min old and she has moved {moved:.0f} nm from its "
                f"middle - kept")
    except Exception:
        return None


def fetch_grid(lat: float, lon: float, kind: str) -> dict | None:
    """Wind ('wind') or wave ('waves') forecast for the grid.

    Open-Meteo first, in one call. If that fails for the wind, MET Norway - see
    metno_grid. The waves have no second source: met.no's locationforecast has no sea state.
    """
    grid = _grid_from_open_meteo(lat, lon, kind)
    if grid or kind != "wind":
        return grid
    print("  ! open-meteo gave no wind grid - asking met.no instead")
    return metno_grid(lat, lon)


def _grid_from_open_meteo(lat: float, lon: float, kind: str) -> dict | None:
    """Wind ('wind') or wave ('waves') forecast for the grid, in one API call."""
    lats, lons = grid_around(lat, lon)
    base, fields = (
        ("https://api.open-meteo.com/v1/forecast?",
         "wind_speed_10m,wind_direction_10m,weather_code,temperature_2m,precipitation")
        if kind == "wind" else
        ("https://marine-api.open-meteo.com/v1/marine?", "wave_height,wave_direction,wave_period")
    )
    params = {
        "latitude": ",".join(lats),
        "longitude": ",".join(lons),
        "hourly": fields,
        "past_days": str(max(1, min(7, (WAKE_HOURS + 23) // 24))),
        "forecast_days": str(max(2, min(16, (GRID_HOURS + 47) // 24))),
        "timezone": "UTC",
    }
    if kind == "wind":
        params["wind_speed_unit"] = "ms"

    data = get_json(base + urllib.parse.urlencode(params), timeout=45)
    if not data:
        return None

    blocks = data if isinstance(data, list) else [data]
    first = (blocks[0].get("hourly") or {}) if blocks else {}
    all_times = first.get("time") or []
    if not all_times:
        return None
    idx, times = _time_index(all_times)

    cells = []
    for b in blocks:
        h = b.get("hourly") or {}
        if kind == "wind":
            speed, direction = h.get("wind_speed_10m") or [], h.get("wind_direction_10m") or []
            if not speed:
                continue
            cell = {"ws": _series(speed, idx, 1), "wd": _series(direction, idx, None),
                    "wc": _series(h.get("weather_code") or [], idx, None),
                    "t2": _series(h.get("temperature_2m") or [], idx, 0),
                    # mm in the hour, for the rain colour on the map (29 December 2026)
                    "pr": _series(h.get("precipitation") or [], idx, 1)}
        else:
            height, direction = h.get("wave_height") or [], h.get("wave_direction") or []
            period = h.get("wave_period") or []
            if not height or all(v is None for v in height):
                continue                                   # land cell - no sea state
            cell = {"hs": _series(height, idx, 1), "wd": _series(direction, idx, None),
                    "tp": _series(period, idx, 0)}
        cell["lat"] = round(float(b.get("latitude", 0)), 3)
        cell["lon"] = round(float(b.get("longitude", 0)), 3)
        cells.append(cell)

    if not cells:
        return None
    print(f"  -> {kind} grid: {len(cells)} points x {len(times)} time steps, from open-meteo")
    return {"generated_utc": iso(now_utc()), "times": times,
            "step_hours": GRID_STEP, "cells": cells, "source": "open-meteo"}


# ---------------------------------------- MET Norway, for when Open-Meteo will not answer

# 13 November 2026, 15:34 UTC: a new runner took over the chain, and from that round on every
# wind figure on the page was null while the waves kept coming. The waves come from
# Open-Meteo's marine host; the wind, the sky and the temperature from its forecast host,
# and that host had stopped answering the job. The log could not say why - it said only
# "could not fetch" - and there was no second source, so a refusal of one host was a page
# with no wind on it.
#
# The second source is MET Norway's locationforecast. It is free, needs no key, and asks two
# things in return: a User-Agent that says who is calling and how to reach them, and that
# a forecast is not fetched again before its Expires - after that, If-Modified-Since, so an
# unchanged one comes back as an empty 304. Both are honoured here. Its data is CC BY 4.0,
# so the page credits it whenever it is what is on screen.
#
# It has no sea state. The waves stay with Open-Meteo's marine host whatever happens here.
METNO_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
REPO_URL = os.environ.get("REPO_URL", "https://github.com/christergronvold-cmd/Sorlandet")
METNO_UA = os.environ.get("METNO_UA", f"sorlandet-tracker/1.0 (+{REPO_URL})")
# Per-place copies of the last answer, for Expires and If-Modified-Since. Outside data/,
# so the job never commits them; they last as long as the runner, which is long enough.
METNO_CACHE = Path(os.environ.get("METNO_CACHE", str(ROOT / ".cache" / "metno")))
# met.no answers one place per request, where Open-Meteo took 81 in one. So the fallback
# grid is coarser - 5 x 5 over the same box, a point every 75 nm - and every point is
# snapped to a fixed quarter-degree lattice, so the next round asks for the SAME places and
# the cache can answer for it. The ladder ahead is snapped to a tenth of a degree, which
# also folds the week she lies at a quay into a single request.
METNO_GRID_CELLS = int(os.environ.get("METNO_GRID_CELLS", "5"))
METNO_GRID_SNAP = 0.25
METNO_AHEAD_SNAP = 0.1
# When neither source answers, the last good forecast is kept for this long rather than
# replaced by nulls. Twelve hours is two or three model runs: old, and the page says so,
# but still a better guess at tomorrow than nothing.
FORECAST_HOLD_H = float(os.environ.get("FORECAST_HOLD_H", "12"))
WIND_KEYS = ("wind_ms", "wind_dir", "gust_ms", "temp_c", "weather_code")

# met.no's symbol names, without the _day/_night/_polartwilight suffix, to the WMO codes
# the page draws (its WMO and WMO_TEXT tables). WMO has no code for sleet that the page
# knows, so sleet goes to the freezing-rain pair and sleet showers to snow showers - the
# nearest glyphs on the page, and not weather Sørlandet is likely to meet on this voyage.
# Anything with thunder in it is a thunderstorm, 95, whatever else it says.
_METNO_WMO = {
    "clearsky": 0, "fair": 1, "partlycloudy": 2, "cloudy": 3, "fog": 45,
    "lightrain": 61, "rain": 63, "heavyrain": 65,
    "lightrainshowers": 80, "rainshowers": 81, "heavyrainshowers": 82,
    "lightsleet": 66, "sleet": 67, "heavysleet": 67,
    "lightsleetshowers": 85, "sleetshowers": 85, "heavysleetshowers": 86,
    "lightsnow": 71, "snow": 73, "heavysnow": 75,
    "lightsnowshowers": 85, "snowshowers": 85, "heavysnowshowers": 86,
}


def metno_wmo(symbol: str | None) -> int | None:
    """'partlycloudy_day' -> 2. Unknown or missing -> None (the page then draws no sky)."""
    if not symbol:
        return None
    base = str(symbol).split("_")[0]
    if "thunder" in base:
        return 95
    return _METNO_WMO.get(base)


def metno_hours(doc: dict) -> dict:
    """met.no's compact answer as {"YYYY-MM-DDTHH:00": {wind_ms, wind_dir, ...}}.

    The sky is the symbol for the period that STARTS at that time - next_1_hours while it
    is hourly, next_6_hours further out - which is how Open-Meteo's hourly weather_code
    reads too. The compact product carries no gusts, so gust_ms stays None from here.
    """
    out = {}
    for e in ((doc or {}).get("properties") or {}).get("timeseries") or []:
        t = str(e.get("time") or "")
        if len(t) < 13:
            continue
        d = e.get("data") or {}
        inst = (d.get("instant") or {}).get("details") or {}
        nxt = d.get("next_1_hours") or d.get("next_6_hours") or d.get("next_12_hours") or {}
        out[t[:13] + ":00"] = {
            "wind_ms": inst.get("wind_speed"),
            "wind_dir": inst.get("wind_from_direction"),
            "gust_ms": inst.get("wind_speed_of_gust"),
            "temp_c": inst.get("air_temperature"),
            "weather_code": metno_wmo((nxt.get("summary") or {}).get("symbol_code")),
            # Only the card "where she is now" uses these; the forecasts carry WIND_KEYS.
            "pressure_hpa": inst.get("air_pressure_at_sea_level"),
            "cloud_pct": inst.get("cloud_area_fraction"),
            "precip_mm": (nxt.get("details") or {}).get("precipitation_amount"),
        }
    return out


def _stamp_dt(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)


def metno_at(hours: dict, stamp: str, max_gap_h: float = 6) -> dict | None:
    """The values at one hour. Beyond about two days met.no steps six hours at a time, so
    an hour in between is drawn on a straight line between its neighbours - the direction
    the short way round - and takes the sky of the period it falls in."""
    if not hours:
        return None
    if stamp in hours:
        return dict(hours[stamp])
    before = max((k for k in hours if k < stamp), default=None)
    after = min((k for k in hours if k > stamp), default=None)
    if not before or not after:
        return None
    t0, t1, t = _stamp_dt(before), _stamp_dt(after), _stamp_dt(stamp)
    span = (t1 - t0).total_seconds()
    if span <= 0 or span > max_gap_h * 3600:
        return None
    f = (t - t0).total_seconds() / span
    a, b = hours[before], hours[after]

    def lin(k):
        if a.get(k) is None or b.get(k) is None:
            return None
        return round(a[k] + (b[k] - a[k]) * f, 1)

    wd = None
    if a.get("wind_dir") is not None and b.get("wind_dir") is not None:
        turn = ((b["wind_dir"] - a["wind_dir"] + 540) % 360) - 180
        wd = round((a["wind_dir"] + turn * f) % 360)
    return {"wind_ms": lin("wind_ms"), "wind_dir": wd, "gust_ms": lin("gust_ms"),
            "temp_c": lin("temp_c"), "weather_code": a.get("weather_code")}


def _http_date(value) -> datetime | None:
    try:
        d = email.utils.parsedate_to_datetime(value)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _metno_tally() -> dict:
    return {"fetched": 0, "not_modified": 0, "cached": 0, "failed": [], "stop": False}


def _tally_words(t: dict) -> str:
    words = f"{t['fetched']} fetched, {t['not_modified']} not modified, " \
            f"{t['cached']} still fresh in the cache"
    if t["failed"]:
        words += f", {len(t['failed'])} failed ({t['failed'][0]})"
    if t["stop"]:
        words += " - stopped asking after that"
    return words


def metno_point(lat: float, lon: float, tally: dict) -> dict | None:
    """met.no's forecast for one place, as metno_hours gives it. None if it would not say.

    Within Expires the cached copy is used without asking. After it, the request carries
    If-Modified-Since and a 304 renews the copy. A 403 or 429 means "stop": the rest of
    the round's places are not asked for, because asking again is what earns the ban.
    """
    if tally.get("stop"):
        return None
    lat, lon = round(lat, 4), round(lon, 4)          # met.no: no more than four decimals
    path = METNO_CACHE / f"{lat:.4f}_{lon:.4f}.json"
    cached = read_json(path, None)
    if cached and cached.get("body"):
        expires = _http_date(cached.get("expires"))
        if expires and expires > now_utc():
            tally["cached"] += 1
            return metno_hours(cached["body"])
    headers = {"User-Agent": METNO_UA}
    if cached and cached.get("body") and cached.get("last_modified"):
        headers["If-Modified-Since"] = cached["last_modified"]
    try:
        status, hdrs, body = _http(f"{METNO_URL}?lat={lat}&lon={lon}", headers=headers,
                                   timeout=20)
    except Exception as exc:
        tally["failed"].append(f"no answer ({exc})")
        tally["stop"] = True
        return None

    def keep(entry):
        try:
            write_json(path, entry, compact=True)
        except OSError:
            pass                                         # a cache that cannot be written is no cache

    if status == 304 and cached and cached.get("body"):
        cached["expires"] = hdrs.get("expires") or cached.get("expires")
        keep(cached)
        tally["not_modified"] += 1
        return metno_hours(cached["body"])
    if status in (200, 203):                             # 203: a product being retired - still good
        try:
            doc = json.loads(body.decode("utf-8"))
        except ValueError:
            tally["failed"].append(f"HTTP {status} but not JSON")
            return None
        keep({"expires": hdrs.get("expires"), "last_modified": hdrs.get("last-modified"),
              "body": doc})
        tally["fetched"] += 1
        return metno_hours(doc)
    tally["failed"].append(f"HTTP {status} {_why(body)}".rstrip())
    if status in (403, 429) or status >= 500:
        tally["stop"] = True                             # refused, or down: the next place won't do better
    return None


def _snap(v: float, step: float) -> float:
    return round(round(v / step) * step, 4)


def _grid_axis() -> list[str]:
    """The hours a wind grid runs over: the same axis _time_index cuts from Open-Meteo.

    It must be the same one. The wind and the wave grids share the page's one time slider
    by INDEX, so a wind grid that started at "now" while the waves started two days back
    would put Tuesday's wind over Sunday's sea.
    """
    back = (now_utc() - timedelta(hours=WAKE_HOURS)).replace(minute=0, second=0, microsecond=0)
    return [(back + timedelta(hours=k)).strftime("%Y-%m-%dT%H:00")
            for k in range(0, WAKE_HOURS + GRID_HOURS + 1, max(1, GRID_STEP))]


def _fill_past(cell: dict, times: list[str], old: dict) -> None:
    """met.no has no past. The hours behind her are taken from the last grid on disk, at
    its nearest point, so the rewind slider still has wind on it."""
    cells = old.get("cells") or []
    where = {t: k for k, t in enumerate(old.get("times") or [])}
    if not cells or not where:
        return
    kx = math.cos(math.radians(cell["lat"]))
    near = min(cells, key=lambda c: (c["lat"] - cell["lat"]) ** 2
               + ((c["lon"] - cell["lon"]) * kx) ** 2)
    if (near["lat"] - cell["lat"]) ** 2 + ((near["lon"] - cell["lon"]) * kx) ** 2 > 1.0:
        return                                           # more than a degree away: not here
    now_stamp = now_utc().strftime("%Y-%m-%dT%H:00")
    for i, t in enumerate(times):
        k = where.get(t)
        if t >= now_stamp or k is None:
            continue
        for key in ("ws", "wd", "wc", "t2"):
            src = near.get(key) or []
            if cell[key][i] is None and k < len(src):
                cell[key][i] = src[k]


def metno_grid(lat: float, lon: float) -> dict | None:
    """The wind grid from met.no: METNO_GRID_CELLS square over the usual box."""
    n = max(2, METNO_GRID_CELLS)
    half_lat = (GRID_SPAN_NM / 2) / 60
    half_lon = min(60.0, (GRID_SPAN_NM / 2) / (60 * max(0.15, math.cos(math.radians(lat)))))
    spots = []
    for i in range(n):
        for j in range(n):
            gl = max(-89.0, min(89.0, lat - half_lat + 2 * half_lat * i / (n - 1)))
            go = (lon - half_lon + 2 * half_lon * j / (n - 1) + 180) % 360 - 180
            s = (_snap(gl, METNO_GRID_SNAP), _snap(go, METNO_GRID_SNAP))
            if s not in spots:
                spots.append(s)

    times = _grid_axis()
    old = read_json(WIND, None) or {}
    tally, cells = _metno_tally(), []
    for a, b in spots:
        hours = metno_point(a, b, tally)
        if not hours:
            continue
        vals = [metno_at(hours, t) or {} for t in times]
        num = lambda v, nd: None if v is None else round(float(v), nd)
        whole = lambda v: None if v is None else int(round(float(v)))
        cell = {"ws": [num(v.get("wind_ms"), 1) for v in vals],
                "wd": [whole(v.get("wind_dir")) for v in vals],
                "wc": [v.get("weather_code") for v in vals],
                "t2": [num(v.get("temp_c"), 0) for v in vals],
                "lat": round(a, 3), "lon": round(b, 3)}
        _fill_past(cell, times, old)
        cells.append(cell)

    mark = "->" if cells else "!"
    print(f"  {mark} wind grid from met.no: {len(cells)} of {len(spots)} points x "
          f"{len(times)} time steps; {_tally_words(tally)}")
    if not cells:
        return None
    return {"generated_utc": iso(now_utc()), "times": times, "step_hours": GRID_STEP,
            "cells": cells, "source": "met.no"}


def refresh_grids(lat: float, lon: float) -> None:
    """Wind and wave grids for the map: kept while fresh, refetched when not.

    If no source gives a wind grid, the last one stays - for up to FORECAST_HOLD_H. Its
    generated_utc is left as it was, so the page can see and say how old it is. Past that
    it is taken off rather than drawn as if it were today's.
    """
    for kind, path in (("wind", WIND), ("waves", WAVES)):
        keep = _grid_still_good(path, lat, lon)
        if keep:
            print(f"  -> {kind} grid {keep}")
            continue
        grid = fetch_grid(lat, lon, kind)
        if grid:
            grid["centre"] = [round(lat, 3), round(lon, 3)]
            write_json(path, grid)
            continue
        if kind != "wind":
            print(f"  -> no {kind} grid this run, keeping the previous one")
            continue
        old = read_json(path, None) or {}
        try:
            age_h = (now_utc() - parse_iso(old["generated_utc"])).total_seconds() / 3600
        except Exception:
            age_h = None
        if not old.get("cells"):
            print("  ! no wind grid from any source, and none on disk to keep")
        elif age_h is not None and age_h <= FORECAST_HOLD_H:
            print(f"  ! no wind grid from any source - keeping the one from "
                  f"{old['generated_utc']} ({age_h:.1f} h old)")
        else:
            write_json(path, {
                "generated_utc": iso(now_utc()), "times": _grid_axis(),
                "step_hours": GRID_STEP, "cells": [], "source": None,
                "dropped": f"no source answered, and the last grid ({old.get('generated_utc')})"
                           f" was older than {FORECAST_HOLD_H:.0f} h"})
            print(f"  ! no wind grid from any source, and the last one is "
                  f"{'?' if age_h is None else f'{age_h:.0f}'} h old - taken off the map")


def metno_for_points(points: list) -> list:
    """met.no's hours for each point of the ladder, None where it would not answer.
    Points that snap to the same place share one request."""
    tally, by_spot, out = _metno_tally(), {}, []
    for p in points:
        spot = (_snap(p["lat"], METNO_AHEAD_SNAP), _snap(p["lon"], METNO_AHEAD_SNAP))
        if spot not in by_spot:
            by_spot[spot] = metno_point(spot[0], spot[1], tally)
        out.append(by_spot[spot])
    print(f"  {'->' if any(out) else '!'} met.no for the forecast ahead: {len(by_spot)} "
          f"place(s) for {len(points)} points; {_tally_words(tally)}")
    return out


class AheadRows(list):
    """fetch_ahead's rows, plus where their wind came from and when (meta)."""
    meta: dict = {}


def hold_wind(rows: list) -> tuple[str, str] | None:
    """Fill rows that have no wind from the last ahead.json, if that forecast is young
    enough. Matched on the hour the forecast is FOR, within three hours: the ladder is
    re-cut from the current hour every round, so exact matches are the exception.

    Returns (the source it came from, when it was fetched), or None if nothing was held.
    The time is the ORIGINAL fetch, carried through every round that holds it again, so
    twelve hours means twelve hours since anyone actually forecast it.
    """
    old = read_json(AHEAD, {}) or {}
    when = old.get("wind_fetched_utc") or old.get("generated_utc")
    try:
        if (now_utc() - parse_iso(when)).total_seconds() > FORECAST_HOLD_H * 3600:
            return None
    except Exception:
        return None
    have = []
    for q in old.get("points") or []:
        try:
            if q.get("wind_ms") is not None:
                have.append((parse_iso(q["time_utc"]), q))
        except Exception:
            continue
    if not have:
        return None
    held = 0
    for r in rows:
        if r.get("wind_ms") is not None:
            continue
        t = parse_iso(r["time_utc"])
        dt, q = min(((abs((t - tq).total_seconds()), q) for tq, q in have),
                    key=lambda x: x[0])
        if dt <= 3 * 3600:
            for k in WIND_KEYS:
                r[k] = q.get(k)
            held += 1
    return (old.get("wind_source") or "open-meteo", when) if held else None


# --------------------------------------------------------- sun, moon, history


def civil_place(ports: list, points: list | None = None) -> dict | None:
    """The port whose clock belongs on the page: the one she is in, else the next."""
    st = voyage_state(ports, points)
    return st["in_port"] or st["to"]


def port_timezone(lat: float, lon: float) -> str | None:
    """The IANA zone name ashore at a place, e.g. Europe/London.

    The name and not the offset, so the page can work out the time for any date - summer
    time included - rather than freezing today's offset into the file.
    """
    data = get_json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
        "latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}",
        "current": "temperature_2m", "timezone": "auto", "forecast_days": "1"}), timeout=25)
    return (data or {}).get("timezone")


def fetch_sun_moon(lat: float, lon: float, points: list | None = None) -> dict | None:
    """Sunrise, sunset and the moon where the ship is, plus the clock ashore.

    Sunrise is asked for in UTC and converted by the page into the port's civil time, so
    the clock and the sun on the card agree with each other.
    """
    data = get_json(
        "https://api.open-meteo.com/v1/forecast?"
        + urllib.parse.urlencode(
            {
                "latitude": f"{lat:.4f}",
                "longitude": f"{lon:.4f}",
                "daily": "sunrise,sunset,daylight_duration",
                "timezone": "UTC",
                "forecast_days": "2",
            }
        )
    )
    out: dict = {"moon": moon_phase()}

    place = civil_place((read_json(DATA / "ports.json", {}).get("ports") or []), points)
    if place:
        tz = port_timezone(float(place["lat"]), float(place["lon"]))
        if tz:
            out.update({"civil_timezone": tz, "civil_place": place["name"],
                        "civil_country": place.get("country")})

    if data:
        daily = data.get("daily") or {}
        sunrise = (daily.get("sunrise") or [None])[0]
        sunset = (daily.get("sunset") or [None])[0]
        seconds = (daily.get("daylight_duration") or [None])[0]
        out.update({
            "sunrise_utc": sunrise,
            "sunset_utc": sunset,
            "daylight_hours": None if seconds is None else round(seconds / 3600, 1),
        })
        print(f"  -> clock ashore: {out.get('civil_place')} ({out.get('civil_timezone')}), "
              f"sunrise {sunrise} UTC, sunset {sunset} UTC")
    return out


def moon_phase(when: datetime | None = None) -> dict:
    """Moon age and illumination, computed locally - no API needed.

    Counts synodic months from a known new moon (6 Jan 2000, 18:14 UTC).
    Good to a few hours, which is plenty for a night watch.
    """
    when = when or now_utc()
    known_new = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
    synodic = 29.530588853
    age = ((when - known_new).total_seconds() / 86400) % synodic
    illum = (1 - math.cos(2 * math.pi * age / synodic)) / 2
    names = [
        (1.85, "new moon"), (5.54, "waxing crescent"), (9.23, "first quarter"),
        (12.91, "waxing gibbous"), (16.61, "full moon"), (20.30, "waning gibbous"),
        (23.99, "last quarter"), (27.68, "waning crescent"), (30.0, "new moon"),
    ]
    name = next(n for limit, n in names if age < limit)
    return {"age_days": round(age, 1), "illumination": round(illum, 2), "phase": name}


def update_history(weather: dict, points: list, fixes: list | None = None) -> None:
    """Keeps one row per day: strongest wind, highest wave, fastest she reported.

    The daily distance is not stored - the page works that out from the track, so
    there is only one source of truth for it.
    """
    today = now_utc().strftime("%Y-%m-%d")
    rows = read_json(HISTORY, {"days": []}).get("days") or []
    by_date = {r["date"]: r for r in rows}
    row = by_date.setdefault(today, {"date": today})

    wind = (weather.get("air") or {}).get("wind_ms")
    gust = (weather.get("air") or {}).get("gust_ms")
    wave = (weather.get("sea") or {}).get("wave_height_m")
    for key, value in (("max_wind_ms", wind), ("max_gust_ms", gust), ("max_wave_m", wave)):
        if value is not None:
            row[key] = max(value, row.get(key) or 0)

    # Fastest she REPORTED that day, and only that. A speed worked out from the step
    # between two positions is not a measurement - it reads low through a tack and high
    # over a short step - and letting those into a daily maximum would be the 11.1-knot
    # bug again, once per day. Every fix heard this run is considered, not just the last
    # one, so a peak in the middle of the window is not missed.
    for fix in (fixes or []):
        if fix.get("sog_derived"):
            continue
        v = clean_sog(fix.get("sog_kn"))
        if v is None or v <= 0:
            continue
        day = str(fix.get("seen_utc") or "")[:10] or today
        r = by_date.setdefault(day, {"date": day})
        r["max_sog_kn"] = round(max(v, r.get("max_sog_kn") or 0), 1)

    if points:
        row["last_position_utc"] = points[-1]["t"]

    days = sorted(by_date.values(), key=lambda r: r["date"])[-400:]
    write_json(HISTORY, {"days": days})
    print(f"  -> history: {len(days)} days recorded")



RECOVERED = DATA / "recovered.json"


def merge_recovered(points: list) -> list:
    """Puts back positions that were heard but never published.

    4 December 2026: from 12:50 to 15:03 UTC every push stopped on a rebase conflict, and
    when the stuck run was cancelled its commits went with it - two hours of her sailing
    out past La Isleta, gone from the map. The run's own log still had one position per
    round, and those are written to data/recovered.json.

    They cannot simply be pasted into track.json by hand: the job rewrites that file every
    few minutes, and a hand edit to it is exactly what wedged the push in the first place.
    This file the job only reads. Any time already in the track is skipped, so it can stay
    where it is.
    """
    extra = (read_json(RECOVERED, {}) or {}).get("points") or []
    have = {pt.get("t") for pt in points}
    # Newest wins everywhere, so a misread time in the future would hold every real
    # position off the page - and keep VesselFinder from being asked - until it came round.
    limit = now_utc() + timedelta(minutes=5)
    late = [pt["t"] for pt in extra if pt.get("t") and parse_iso(pt["t"]) > limit]
    if late:
        print(f"  ! {RECOVERED.name}: left out, in the future: {', '.join(late)}",
              file=sys.stderr)
    new = [dict(pt) for pt in extra
           if pt.get("t") and pt["t"] not in have and pt["t"] not in late
           and pt.get("lat") is not None and pt.get("lon") is not None]
    if not new:
        return points
    print(f"  -> put back {len(new)} recovered position(s) from {RECOVERED.name}")
    return sorted(points + new, key=lambda pt: pt.get("t") or "")


def drop_spikes(points: list) -> list:
    """Drops a lone fix that jumps away from a ship lying still and comes straight back.

    25 November 2026, 02:49 UTC. She lay moored in Las Palmas, broadcasting NAVSTAT 5 at
    nought knots, and one report put her 2.6 nm due north - the same longitude to the
    fifth decimal, the latitude off by exactly 0.043 degrees - and the next one, forty
    minutes later, had her back at the quay. A garbled position, not a passage. The map
    drew it as a needle sticking north out of the harbour for nine days.

    The test is deliberately narrow: the fixes either side within a few cables of each
    other, the one between them more than a mile from both, and none of the three
    claiming she was moving. A ship really sailing out and back reports speed - on 2
    November she came up the Guadalquivir at four knots, anchored five miles on and later
    went back, and that one has to stay.
    """
    if len(points) < 3:
        return points
    kept = [points[0]]
    dropped = 0
    for i in range(1, len(points) - 1):
        a, b, c = kept[-1], points[i], points[i + 1]
        try:
            pa, pb, pc = ((x["lat"], x["lon"]) for x in (a, b, c))
            still = all(x.get("sog") is None or float(x["sog"]) < 1.0 for x in (a, b, c))
            if (still and nm_between(pa, pc) < 0.3
                    and nm_between(pa, pb) > 1.0 and nm_between(pb, pc) > 1.0):
                dropped += 1
                continue
        except Exception:
            pass
        kept.append(b)
    kept.append(points[-1])
    if dropped:
        print(f"  -> dropped {dropped} stray position(s) from the track")
    return kept


def thin_track(points: list) -> list:
    """Keeps recent points as they are and spaces out the older ones."""
    if not points:
        return points
    now = now_utc()
    kept, last_t = [], {}
    for pt in points:
        try:
            t = parse_iso(pt["t"])
        except Exception:
            kept.append(pt)
            continue
        age_days = (now - t).total_seconds() / 86400
        spacing = next(m for d, m in THIN_RULES if age_days <= d)
        if spacing == 0:
            kept.append(pt)
            continue
        prev = last_t.get(spacing)
        if prev is None or (t - prev).total_seconds() / 60 >= spacing:
            kept.append(pt)
            last_t[spacing] = t
    if len(kept) != len(points):
        print(f"  -> thinned track from {len(points)} to {len(kept)} points")
    return kept


# ------------------------------------------------- routing and weather ahead
# A 107 KB bitmap of the Atlantic marks open sea at 0.1 degrees with about 6 km
# clearance from land, built from Natural Earth 1:10m coastlines. With it the script
# can work out the sea route from wherever she actually is to the next port, and ask
# for the forecast at the places she will be, at the times she will be there.

SEAGRID_BIN = DATA / "seagrid.bin"
SEAGRID_META = DATA / "seagrid.json"
AHEAD = DATA / "ahead.json"
# Inside this, no route line: the sea grid the route is searched on keeps six kilometres
# clear of land, which is wider than Bressay Sound, so the last mile cannot be drawn
# without putting it ashore. Matches AHEAD_MIN_NM on the page.
AHEAD_CLEAR_NM = 4.0
WAKE = DATA / "wake.json"
COURSE = DATA / "course.json"
ORBIT = DATA / "orbit.json"
POLAR = DATA / "polar.json"
# Forecast points along the projected route. The ladder is trimmed to the leg, so a
# two-day hop shows only the near steps and a two-week ocean crossing reaches as far as
# the models do. Open-Meteo's marine model stops at 8 days, so 168 h is the ceiling.
AHEAD_LADDER = [int(h) for h in os.environ.get(
    "AHEAD_HOURS", "0,6,12,24,36,48,72,96,120,144,168").split(",")]
AHEAD_MAX_HOURS = int(os.environ.get("AHEAD_MAX_HOURS", "168"))
CRUISE_KN = float(os.environ.get("CRUISE_KN", "5.5"))     # used when she is lying still

_grid = None


def sea_grid():
    """Loads the bitmap once. Returns None if the files are missing."""
    global _grid
    if _grid is None:
        try:
            meta = json.loads(SEAGRID_META.read_text(encoding="utf-8"))
            _grid = (meta, SEAGRID_BIN.read_bytes())
        except Exception as exc:
            print(f"  ! no sea grid ({exc}) - routing ahead is skipped", file=sys.stderr)
            _grid = (None, None)
    return _grid if _grid[0] else None


def _is_sea(i: int, j: int) -> bool:
    meta, bits = _grid
    if not (0 <= i < meta["nlat"] and 0 <= j < meta["nlon"]):
        return False
    k = i * meta["nlon"] + j
    return bool(bits[k >> 3] & (1 << (k & 7)))


def _cell(lat: float, lon: float):
    meta = _grid[0]
    return (round((lat - meta["lat0"]) / meta["step"]),
            round((lon - meta["lon0"]) / meta["step"]))


def _coord(i: int, j: int):
    meta = _grid[0]
    return (meta["lat0"] + i * meta["step"], meta["lon0"] + j * meta["step"])


# ---------------------------------------------------------------- is this line on land?
#
# A separate, blunter question than "is this cell navigable". The sea mask keeps six
# kilometres clear of land, so it calls Lerwick harbour, Bressay Sound and the quay at
# Dublin "land" - which is fine for a router that must not steer her into a rock, and
# useless as a test of whether a line drawn on the map is obviously wrong.
#
# This asks the coarser question a reader asks: does the line run WELL inland. A sample
# counts only if every cell in the three-by-three block around it is land too, so a
# harbour, a sound or a five-kilometre peninsula never trips it, while Sutherland, Ulster
# and Jutland always do.
#
# It exists because of one line. On 6 September the sailing course to Dublin ran out of
# forecast 127 miles short and the goal was appended anyway: a straight line from off
# Kintyre across County Down, Armagh and Louth. Nobody would have seen it until she
# sailed on the 10th, when it would have been the first thing on the map.
def _deep_land(lat: float, lon: float, ring: int = 1) -> bool:
    if not sea_grid():
        return False
    meta = _grid[0]
    ci, cj = _cell(lat, lon)
    # Off the edge of the bitmap is not a claim about land - it is the absence of one.
    # _is_sea answers False outside its bounds, which is right for a router that must not
    # step into the unknown and exactly wrong here: it would call the open Atlantic south
    # of the mask "inland" and refuse to draw the crossing to Fernando de Noronha.
    if not (0 <= ci < meta["nlat"] and 0 <= cj < meta["nlon"]):
        return False
    for di in range(-ring, ring + 1):
        for dj in range(-ring, ring + 1):
            if _is_sea(ci + di, cj + dj):
                return False
    return True


def mark_gaps(points: list) -> int:
    """Flag the legs of the track we cannot vouch for, so the page stops drawing them.

    "Jeg tipper at de ikke rapportere ofte nok, men det ser ut som om de har kjort over
    land." He is right about the picture and, as it turns out, wrong about the cause: on
    the way down the west coast of Scotland she reported every two to fifteen minutes,
    which is plenty. What she also did was sail through the Sound of Mull, past Lochaline
    and in to Oban - water a kilometre wide - and there the few long silences do not draw
    a shortcut, they draw a line over Mull.

    So the test is not "how often does she report". It is "could we possibly know the way
    she went". Two gaps of three and a half hours on 12 September each put twenty miles
    between one fix and the next among the islands; a straight line across those is an
    invention. The legs either side of them, minutes apart, trace the sound exactly and
    must be kept.

    Offshore the same silence is harmless - there is nothing to hit - so the question is
    asked only where the sea mask says she is within about six kilometres of land. That
    mask is far too coarse to tell us whether a particular line clips a headland (the
    whole of Lerwick harbour fits in one of its cells), but it is entirely good enough to
    answer "is she inshore", which is all that is being asked of it here.

    Sets "x": 1 on the LATER point of each such leg. Recomputed for the whole track every
    run, so points written before this existed are judged too.
    """
    if not sea_grid() or len(points or []) < 2:
        return 0
    flagged = 0
    for i in range(1, len(points)):
        a, b = points[i - 1], points[i]
        points[i].pop("x", None)
        try:
            mins = (parse_iso(b["t"]) - parse_iso(a["t"])).total_seconds() / 60
        except Exception:
            continue
        if mins <= INSHORE_GAP_MIN:
            continue
        p0 = (float(a["lat"]), float(a["lon"]))
        p1 = (float(b["lat"]), float(b["lon"]))
        d = nm_between(p0, p1)
        if d < 1.0:                      # she has not gone anywhere; nothing to invent
            continue
        n = max(2, int(d / 2.0) + 1)
        inshore = False
        for k in range(n + 1):
            f = k / n
            cell = _cell(p0[0] + (p1[0] - p0[0]) * f, p0[1] + (p1[1] - p0[1]) * f)
            if not _is_sea(*cell):
                inshore = True
                break
        if inshore:
            points[i]["x"] = 1
            flagged += 1
    return flagged


def line_over_land(route, free=(), free_nm: float = 10.0, sample_nm: float = 3.0):
    """Index of the first leg of `route` that runs well inland, or None if the line is
    honest. `free` are the points a line is allowed to be inland near - her own position
    and the berth she is heading for, both of which sit inside the mask's clearance."""
    if not sea_grid() or not route or len(route) < 2:
        return None
    for k in range(1, len(route)):
        a, b = (route[k - 1][0], route[k - 1][1]), (route[k][0], route[k][1])
        d = nm_between(a, b)
        if d <= 0:
            continue
        n = max(2, int(d / sample_nm) + 1)
        for i in range(n + 1):
            f = i / n
            la = a[0] + (b[0] - a[0]) * f
            lo = a[1] + (b[1] - a[1]) * f
            if not _deep_land(la, lo):
                continue
            if any(nm_between((la, lo), q) <= free_nm for q in free):
                continue
            return k
    return None


def _nearest_sea(lat: float, lon: float, radius: int = 25):
    ci, cj = _cell(lat, lon)
    if _is_sea(ci, cj):
        return (ci, cj)
    for r in range(1, radius + 1):
        best = None
        for di in range(-r, r + 1):
            for dj in range(-r, r + 1):
                if max(abs(di), abs(dj)) != r:
                    continue
                if _is_sea(ci + di, cj + dj):
                    d = di * di + dj * dj
                    if best is None or d < best[0]:
                        best = (d, ci + di, cj + dj)
        if best:
            return (best[1], best[2])
    return None


def sea_route(start: tuple, goal: tuple) -> list | None:
    """A* across the sea bitmap. Returns a list of (lat, lon) including both ends."""
    import heapq

    if not sea_grid():
        return None
    a, b = _nearest_sea(*start), _nearest_sea(*goal)
    if not a or not b:
        return None

    neigh = [(di, dj) for di in (-1, 0, 1) for dj in (-1, 0, 1) if (di, dj) != (0, 0)]
    g = {a: 0.0}
    came: dict = {}
    heap = [(nm_between(_coord(*a), _coord(*b)), a)]
    seen = set()
    guard = 0
    while heap:
        guard += 1
        if guard > 400000:                     # never let one run stall the job
            print("  ! routing gave up after 400k nodes", file=sys.stderr)
            return None
        _, cur = heapq.heappop(heap)
        if cur == b:
            path = [cur]
            while cur in came:
                cur = came[cur]
                path.append(cur)
            path.reverse()
            pts = [start] + [_coord(*c) for c in path] + [goal]
            return _thin_route(pts)
        if cur in seen:
            continue
        seen.add(cur)
        for di, dj in neigh:
            n = (cur[0] + di, cur[1] + dj)
            if not _is_sea(*n):
                continue
            ng = g[cur] + nm_between(_coord(*cur), _coord(*n))
            if ng < g.get(n, 1e18):
                g[n] = ng
                came[n] = cur
                heapq.heappush(heap, (ng + nm_between(_coord(*n), _coord(*b)), n))
    return None


def _clear(a: tuple, b: tuple) -> bool:
    steps = max(2, int(nm_between(a, b) / 3))
    for k in range(steps + 1):
        la = a[0] + (b[0] - a[0]) * k / steps
        lo = a[1] + (b[1] - a[1]) * k / steps
        if not _is_sea(*_cell(la, lo)):
            return False
    return True


def _thin_route(points: list) -> list:
    out = [points[0]]
    i = 0
    while i < len(points) - 1:
        j = len(points) - 1
        while j > i + 1 and not _clear(points[i], points[j]):
            j -= 1
        out.append(points[j])
        i = j
    return out


def made_good_kn(points: list, target: tuple, window_h: float,
                 cap_kn: float = 12.0) -> float | None:
    """How fast she has actually been closing on the target, over the last window_h.

    Not her speed through the water: a square rigger tacking makes seven knots through the
    water and two towards where she is going. What the projection needs is the second
    number - the rate at which the distance still to run is shrinking - and the only honest
    place to get it is her own track.
    """
    if len(points) < 2:
        return None
    try:
        t_end = parse_iso(points[-1]["t"])
    except Exception:
        return None
    cutoff = t_end - timedelta(hours=window_h)
    start = None
    for q in points:
        try:
            if parse_iso(q["t"]) >= cutoff:
                start = q
                break
        except Exception:
            continue
    if start is None:
        return None

    # A least-squares slope through every fix in the window, not the difference between the
    # first and the last. Two-point arithmetic is exactly what produced the phantom 11-knot
    # speed record: one bad fix at either end moves the answer a long way, and here it would
    # move the whole projection with it. With fifty fixes in six hours, one outlier barely
    # shifts the line.
    rows = []
    for q in points:
        try:
            t = parse_iso(q["t"])
        except Exception:
            continue
        if t < cutoff:
            continue
        rows.append(((t - cutoff).total_seconds() / 3600,
                     nm_between((q["lat"], q["lon"]), target)))
    if len(rows) < 2:
        return None
    span = rows[-1][0] - rows[0][0]
    if span < 1:
        return None
    n = len(rows)
    mx = sum(x for x, _ in rows) / n
    my = sum(y for _, y in rows) / n
    var = sum((x - mx) ** 2 for x, _ in rows)
    if var <= 0:
        return None
    slope = sum((x - mx) * (y - my) for x, y in rows) / var   # nm per hour, negative = closing
    return min(cap_kn, -slope)


# How quickly the pace eases from what she is doing now towards what the plan implies.
PACE_TAU_H = float(os.environ.get("PACE_TAU_H", "18"))
# The most this ship credibly makes good on a destination, day in day out. A ceiling on the
# measured rate, so one strange stretch of track cannot launch the projection into orbit.
PACE_MAX_KN = float(os.environ.get("PACE_MAX_KN", "10"))

# How far back to look for a transmitted navigational status.
ENGINE_WINDOW_H = float(os.environ.get("ENGINE_WINDOW_H", "6"))


def under_engine(points: list | None, window_h: float = ENGINE_WINDOW_H) -> bool | None:
    """Is she motoring? True for engine, False for sail, None when she has not said.

    Nav status 0 is under way using engine, 8 is under sail; the track keeps those two
    and nothing else. It matters here because the route drawn ahead of her is the
    SAILING COURSE - the boards a square rigger would steer against the forecast wind,
    with the tacks marked. While she is motoring she steers none of them: she goes where
    she is pointed. Leaving Dublin on 20 September she transmitted status 0 on every one
    of 124 messages and made five and a half knots in three knots of wind, while the map
    drew her nine tacks she was never going to make. That is not a wrong course, it is a
    course for a passage that is not happening.

    None rather than False when she has said nothing recently: an old status is not
    evidence about now, and with no evidence the sailing course stands, which is what
    the page did before this existed.
    """
    cut = now_utc() - timedelta(hours=window_h)
    for p in reversed(points or []):
        ns = p.get("ns")
        # Only the two values that answer THIS question. The track carries 1 (at anchor)
        # and 5 (moored) as well now, and "she is not under engine" is not a thing to
        # conclude about a ship that is not going anywhere at all.
        if ns not in (0, 8):
            continue
        try:
            when = parse_iso(p["t"])
        except Exception:
            continue
        if when < cut:
            break
        return ns == 0
    return None


def pace_along(legs_nm: float, vmg_kn: float | None, plan_h: float | None,
               cruise_kn: float, hold_h: float = 24.0, tau_h: float = PACE_TAU_H,
               source: str = "made good"):
    """Distance along the route at hour h, and a word for what it is based on.

    Two questions were being answered with one number, and each answer ruined the other.
    "Where is she in six hours" wants the rate she is actually making good. "When is she
    due" wants the plan, which on the Lerwick leg allows about eleven days for two hundred
    and fifty miles - a shade under one knot. Spreading the whole distance across the whole
    plan, which is what this did first, made her creep five miles in six hours while she was
    in fact making forty. Using her observed rate for the whole passage had her alongside a
    week early, which she certainly will not be.

    So: she is assumed to keep up her measured rate for `hold_h` - the same span it was
    measured over - and then to ease towards a residual chosen so that the route still lands
    on the day the plan says she is due.

    The flat first stretch matters. An exponential that starts decaying immediately covers
    noticeably less in its first day than the rate it started from, which is a strange thing
    to tell a reader: "she made 78 miles yesterday, so tomorrow, 51". Holding it means the
    first day of the projection really is her last day's progress.
    """
    if vmg_kn is None or vmg_kn <= 0.1:
        if plan_h and plan_h > 1:
            rate = max(0.05, legs_nm / plan_h)
            return (lambda h: rate * h), "plan", rate
        rate = max(0.5, min(cruise_kn, vmg_kn or cruise_kn))
        return (lambda h: rate * h), "cruise", rate

    v0 = min(vmg_kn, cruise_kn)
    steady = (lambda h: v0 * h), source, v0
    if not plan_h or plan_h <= 1:
        return steady

    hold = max(0.0, min(hold_h, plan_h))
    held = v0 * hold
    if held >= legs_nm:
        return steady            # she gets there inside the held stretch; nothing to ease to

    rest_h = plan_h - hold
    k = tau_h * (1 - math.exp(-rest_h / tau_h))
    if rest_h - k <= 1:                        # the plan ends inside the easing window
        return steady
    resid = (legs_nm - held - v0 * k) / (rest_h - k)
    resid = max(0.05, min(cruise_kn, resid))

    def distance_at(h: float) -> float:
        if h <= hold:
            return v0 * h
        g = h - hold
        return held + resid * g + (v0 - resid) * tau_h * (1 - math.exp(-g / tau_h))

    return distance_at, f"{source} easing to the plan", v0


# How fresh a reported speed must be to pace the route on, and how long it is then held.
REPORTED_FRESH_H = float(os.environ.get("REPORTED_FRESH_H", "3"))
REPORTED_HOLD_H = float(os.environ.get("REPORTED_HOLD_H", "6"))


def reported_rate(points: list | None, route: list) -> dict | None:
    """Her newest REPORTED speed, as progress along the route, or None.

    Christer, 26 December 2026: the line has to move with the speed she reports, from his
    MarineTraffic screenshots or from AIS. The 24-hour made-good rate did not: after a night
    becalmed in the doldrums it was 1.2 knots, so the slider had her eleven miles on in a
    day while she was already making five.

    Only a speed she sent herself counts - a fix carrying sog, not one where the job worked
    it out from two positions ("d"), and not one older than REPORTED_FRESH_H. Over the
    ground is not along the route: on a cross tack she can make seven knots and close on
    nothing, so it is the part of her speed that lies along the route's opening leg.
    """
    if not points or not route or len(route) < 2:
        return None
    cut = now_utc() - timedelta(hours=REPORTED_FRESH_H)
    for p in reversed(points):
        try:
            when = parse_iso(p["t"])
        except Exception:
            continue
        if when < cut:
            return None
        if p.get("sog") is None or p.get("d"):
            continue
        sog = float(p["sog"])
        along = sog
        if p.get("cog") is not None and sog > 0:
            # The route's opening direction: towards the first point ten miles along it,
            # so a stub of a first leg cannot swing it.
            aim, run = route[-1], 0.0
            for i in range(1, len(route)):
                run += nm_between(route[i - 1], route[i])
                if run >= 10:
                    aim = route[i]
                    break
            off = math.radians(abs(((float(p["cog"]) - bearing(route[0], aim)) + 180) % 360 - 180))
            along = max(0.0, sog * math.cos(off))
        return {"kn": along, "sog": sog, "cog": p.get("cog"), "t": p["t"],
                "by": p.get("by") or "ais"}
    return None


def positions_ahead(route: list, distance_at, hours: list, wait_h: float = 0.0) -> list:
    """Walks along the route and notes where she will be at each hour on the ladder.

    distance_at(h) gives how far along the route she is after h hours of sailing - a
    function rather than a speed, because the pace is not constant (see pace_along).

    wait_h holds her at the start until she is due to sail, so a leg that begins after a
    stay in port does not have her creeping out of the harbour on day one.
    """
    legs = [nm_between(route[i - 1], route[i]) for i in range(1, len(route))]
    total = sum(legs)
    out = []
    for h in hours:
        want = distance_at(max(0.0, h - wait_h))
        if want > total:                       # she arrives before this hour
            break
        run = 0.0
        for i, leg in enumerate(legs):
            if run + leg >= want:
                f = (want - run) / leg if leg else 0
                a, b = route[i], route[i + 1]
                out.append({"hours": h, "where": "sea",
                            "lat": round(a[0] + (b[0] - a[0]) * f, 4),
                            "lon": round(a[1] + (b[1] - a[1]) * f, 4)})
                break
            run += leg
    return out


def positions_after_arrival(port: dict, ports: list, hours: list) -> list:
    """Where she will be once this leg is over: alongside, then on her way again.

    The ladder used to stop dead at her own arrival, and the card with it. Thirty miles off
    Lerwick that left a single tile six hours out - the forecast for the week she is
    actually going to spend there simply vanished, at the moment it became most useful.
    A family looking at the coming days wants the weather where she will BE, and for four
    of those days that is a quay in Shetland.

    After she sails the plan is all we have: no course has been routed for the next leg
    yet, so the position is walked along the straight line to the port after this one at
    her cruising speed. Each point says which of the three it is, so the page can too.
    """
    if not hours:
        return []
    here = (float(port["lat"]), float(port["lon"]))
    nxt = None
    for i, q in enumerate(ports):
        if q is port and i + 1 < len(ports):
            nxt = ports[i + 1]
            break
    depart = None
    if port.get("depart"):
        try:
            depart = parse_iso(port["depart"] + "T12:00:00Z")
        except Exception:
            depart = None

    out = []
    for h in hours:
        when = now_utc() + timedelta(hours=h)
        if depart and nxt and when > depart:
            goal = (float(nxt["lat"]), float(nxt["lon"]))
            total = nm_between(here, goal)
            run = (when - depart).total_seconds() / 3600 * CRUISE_KN
            f = min(1.0, run / total) if total else 1.0
            out.append({"hours": h, "where": "onward", "port": nxt["name"],
                        "lat": round(here[0] + (goal[0] - here[0]) * f, 4),
                        "lon": round(here[1] + (goal[1] - here[1]) * f, 4)})
        else:
            out.append({"hours": h, "where": "port", "port": port["name"],
                        "lat": round(here[0], 4), "lon": round(here[1], 4)})
    return out


def fetch_ahead(points: list) -> list:
    """Wind and sea state at each projected position, at the hour she gets there."""
    if not points:
        return []
    lats = ",".join(f"{p['lat']:.4f}" for p in points)
    lons = ",".join(f"{p['lon']:.4f}" for p in points)
    base_hour = now_utc().replace(minute=0, second=0, microsecond=0)
    furthest = max(p["hours"] for p in points)
    days_needed = max(2, min(16, furthest // 24 + 2))

    air = get_json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
        "latitude": lats, "longitude": lons,
        "hourly": "wind_speed_10m,wind_direction_10m,wind_gusts_10m,temperature_2m,weather_code",
        "wind_speed_unit": "ms", "forecast_days": str(days_needed), "timezone": "UTC"}), timeout=45)
    sea = get_json("https://marine-api.open-meteo.com/v1/marine?" + urllib.parse.urlencode({
        "latitude": lats, "longitude": lons,
        "hourly": "wave_height,wave_direction,wave_period",
        "forecast_days": str(min(8, days_needed)), "timezone": "UTC"}), timeout=45)

    def block(data, k):
        if not data:
            return {}
        blocks = data if isinstance(data, list) else [data]
        return (blocks[k].get("hourly") or {}) if k < len(blocks) else {}

    # Open-Meteo first. If it gave no wind at all, MET Norway; if that gives nothing
    # either, hold_wind below puts back the last good forecast. The waves are Open-Meteo's
    # marine host either way.
    air_ok = any(block(air, k).get("wind_speed_10m") for k in range(len(points)))
    source = "open-meteo" if air_ok else None
    met = [None] * len(points)
    if not air_ok:
        print("  ! open-meteo gave no wind for the forecast ahead - asking met.no instead")
        met = metno_for_points(points)
        if any(met):
            source = "met.no"

    out = []
    for k, p in enumerate(points):
        when = base_hour + timedelta(hours=p["hours"])
        stamp = when.strftime("%Y-%m-%dT%H:00")
        a, s = block(air, k), block(sea, k)
        ai = a.get("time", []).index(stamp) if stamp in (a.get("time") or []) else None
        si = s.get("time", []).index(stamp) if stamp in (s.get("time") or []) else None
        pick = lambda d, key, i: (d.get(key) or [None])[i] if i is not None and d.get(key) else None
        m = (metno_at(met[k], stamp) if met[k] else None) or {}
        row = {
            "hours": p["hours"], "time_utc": iso(when), "lat": p["lat"], "lon": p["lon"],
            "wind_ms": pick(a, "wind_speed_10m", ai) if air_ok else m.get("wind_ms"),
            "wind_dir": pick(a, "wind_direction_10m", ai) if air_ok else m.get("wind_dir"),
            "gust_ms": pick(a, "wind_gusts_10m", ai) if air_ok else m.get("gust_ms"),
            "temp_c": pick(a, "temperature_2m", ai) if air_ok else m.get("temp_c"),
            "weather_code": pick(a, "weather_code", ai) if air_ok else m.get("weather_code"),
            "wave_m": pick(s, "wave_height", si),
            "wave_dir": pick(s, "wave_direction", si),
            "wave_period_s": pick(s, "wave_period", si),
        }
        # Whatever the caller knew about the place comes through with it.
        #
        # This builds a fresh row out of the forecast, and in doing so it used to throw
        # away "where" and "port" - the two fields that say whether that hour finds her at
        # sea, alongside, or on her way to the port after this one. positions_ahead and
        # positions_after_arrival both set them with some care, and the page reads them to
        # write "in Sevilla" under a tile. Neither survived the trip.
        #
        # The holding branch had noticed and put "where" back on afterwards, which fixed
        # the card in port and hid the fault everywhere else: all the way across the
        # Atlantic every tile came out unlabelled, and the day she arrives looked like any
        # other day at sea. A field a caller has to remember to restore is a field the next
        # caller will forget.
        for key in ("where", "port"):
            if p.get(key) is not None:
                row[key] = p[key]
        out.append(row)

    fresh = sum(1 for r in out if r["wind_ms"] is not None)
    held = hold_wind(out) if fresh < len(out) else None
    rows = AheadRows(out)
    if held:
        # Some or all of it is the old forecast, so the file is dated by the old one.
        rows.meta = {"wind_source": source if fresh else held[0],
                     "wind_fetched_utc": held[1], "wind_held": True}
    elif fresh:
        rows.meta = {"wind_source": source, "wind_fetched_utc": iso(now_utc()),
                     "wind_held": False}
    else:
        rows.meta = {"wind_source": None, "wind_fetched_utc": None, "wind_held": False}
    kept = sum(1 for r in out if r["wind_ms"] is not None) - fresh
    print(f"  {'->' if fresh or kept else '!'} forecast ahead: wind from {source or 'no source'}"
          f" for {fresh} of {len(out)} points"
          + (f", {kept} held from the forecast fetched {held[1]} ({held[0]})" if held else "")
          + ("" if fresh or kept else " - no source answered and nothing young enough to hold"))
    return rows


# ------------------------------------------------------- where she has been, and in what

# How far back the rewind slider can go. Kept modest on purpose: this is "what was it
# like last night", not an archive. Open-Meteo serves past hours from the same endpoints
# through past_days, so no separate historical API and no key.
def position_at(points: list, when: datetime) -> dict | None:
    """Where she was at a given moment, interpolated between the two nearest fixes.

    Returns None outside the track, and None across a gap longer than three hours -
    drawing a straight line through a two-day AIS silence would be an invention, not
    a position.
    """
    if len(points) < 2:
        return None
    lo, hi = 0, len(points) - 1
    try:
        if when < parse_iso(points[0]["t"]) or when > parse_iso(points[-1]["t"]):
            return None
    except Exception:
        return None
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if parse_iso(points[mid]["t"]) <= when:
            lo = mid
        else:
            hi = mid
    a, b = points[lo], points[hi]
    ta, tb = parse_iso(a["t"]), parse_iso(b["t"])
    span = (tb - ta).total_seconds()
    if span > 3 * 3600:
        return None
    f = 0.0 if span <= 0 else (when - ta).total_seconds() / span
    return {
        "lat": a["lat"] + (b["lat"] - a["lat"]) * f,
        "lon": a["lon"] + (b["lon"] - a["lon"]) * f,
        "sog": a.get("sog") if f < 0.5 else b.get("sog"),
        "ns": a.get("ns") if f < 0.5 else b.get("ns"),
        "cog": a.get("cog") if f < 0.5 else b.get("cog"),
    }


def fetch_past(slots: list) -> list:
    """Wind and sea state at each past position, at the hour she was there.

    One call to each API for the whole set: the coordinates go in comma-separated and
    Open-Meteo answers with one block per location. past_days carries the history.
    """
    if not slots:
        return []
    lats = ",".join(f"{s['lat']:.4f}" for s in slots)
    lons = ",".join(f"{s['lon']:.4f}" for s in slots)
    span_h = (now_utc() - parse_iso(slots[0]["t"])).total_seconds() / 3600
    past_days = max(1, min(7, int(span_h // 24) + 1))

    air = get_json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
        "latitude": lats, "longitude": lons,
        "hourly": "wind_speed_10m,wind_direction_10m,wind_gusts_10m,temperature_2m,weather_code",
        "wind_speed_unit": "ms", "past_days": str(past_days), "forecast_days": "1",
        "timezone": "UTC"}), timeout=45)
    sea = get_json("https://marine-api.open-meteo.com/v1/marine?" + urllib.parse.urlencode({
        "latitude": lats, "longitude": lons,
        "hourly": "wave_height,wave_direction,wave_period",
        "past_days": str(past_days), "forecast_days": "1", "timezone": "UTC"}), timeout=45)

    def block(data, k):
        if not data:
            return {}
        blocks = data if isinstance(data, list) else [data]
        return (blocks[k].get("hourly") or {}) if k < len(blocks) else {}

    # met.no has no past - its series begins at the current hour - so when Open-Meteo will
    # not answer it can fill only the hour she is in now. That is still worth having: the
    # job runs every half hour, each hour is "now" once, and an hour that got weather is
    # kept by _build_wake, so the wake fills in hour by hour for as long as Open-Meteo is
    # out. Hours already past stay empty and are asked for again from Open-Meteo next round.
    air_ok = any(block(air, k).get("wind_speed_10m") for k in range(len(slots)))
    met = {}
    if not air_ok:
        now_stamp = now_utc().strftime("%Y-%m-%dT%H:00")
        current = [k for k, sl in enumerate(slots)
                   if parse_iso(sl["t"]).strftime("%Y-%m-%dT%H:00") >= now_stamp]
        if current:
            tally = _metno_tally()
            for k in current:
                met[k] = metno_point(_snap(slots[k]["lat"], METNO_AHEAD_SNAP),
                                     _snap(slots[k]["lon"], METNO_AHEAD_SNAP), tally)
            print(f"  {'->' if any(met.values()) else '!'} wake: open-meteo gave no weather;"
                  f" met.no for the current hour ({len(current)} of {len(slots)} hours -"
                  f" it has no past); {_tally_words(tally)}")
        else:
            print(f"  ! wake: open-meteo gave no weather for {len(slots)} past hours, and"
                  f" met.no has no past to ask")

    out = []
    for k, slot in enumerate(slots):
        stamp = parse_iso(slot["t"]).strftime("%Y-%m-%dT%H:00")
        a, sea_b = block(air, k), block(sea, k)
        ai = a.get("time", []).index(stamp) if stamp in (a.get("time") or []) else None
        si = sea_b.get("time", []).index(stamp) if stamp in (sea_b.get("time") or []) else None
        pick = lambda d, key, i: (d.get(key) or [None])[i] if i is not None and d.get(key) else None
        m = (metno_at(met[k], stamp) if met.get(k) else None) or {}
        row = {**slot,
               "wind_ms": pick(a, "wind_speed_10m", ai) if air_ok else m.get("wind_ms"),
               "wind_dir": pick(a, "wind_direction_10m", ai) if air_ok else m.get("wind_dir"),
               "gust_ms": pick(a, "wind_gusts_10m", ai) if air_ok else m.get("gust_ms"),
               "temp_c": pick(a, "temperature_2m", ai) if air_ok else m.get("temp_c"),
               "weather_code": pick(a, "weather_code", ai) if air_ok else m.get("weather_code"),
               "wave_m": pick(sea_b, "wave_height", si),
               "wave_dir": pick(sea_b, "wave_direction", si),
               "wave_period_s": pick(sea_b, "wave_period", si)}
        if not air_ok and row["wind_ms"] is not None:
            row["source"] = "met.no"
        out.append(row)
    return out


def build_wake(points: list) -> None:
    """One entry per whole hour for the last WAKE_HOURS: where she was, and the weather
    that was actually there.

    Entries already fetched are kept, so a run only asks about the hours that are new -
    normally one or two. That keeps the file honest as history rather than re-deriving it
    from today's model run every time.

    Wrapped, like every other builder: this was the only one without a guard, so one odd
    answer from the weather API took down the polar, the course, the projection, the orbit
    and the history that all run after it.
    """
    try:
        _build_wake(points)
    except Exception as exc:
        print(f"  ! wake failed: {exc}", file=sys.stderr)


def _build_wake(points: list) -> None:
    if len(points) < 2:
        return
    kept = {e["t"]: e for e in (read_json(WAKE, {}) or {}).get("hours", [])
            if isinstance(e, dict) and e.get("t")}

    top = now_utc().replace(minute=0, second=0, microsecond=0)
    window = [top - timedelta(hours=h) for h in range(WAKE_HOURS, -1, -1)]
    wanted, missing = [], []
    for when in window:
        stamp = iso(when)
        where = position_at(points, when)
        if not where:
            continue                              # outside the track, or across a silence
        old = kept.get(stamp)
        if old and old.get("wind_ms") is not None:
            wanted.append({**old, **where, "t": stamp})   # refresh the position, keep the weather
        else:
            slot = {"t": stamp, **where}
            wanted.append(slot)
            missing.append(slot)

    if missing:
        # Open-Meteo takes a bounded number of locations per call, so ask in chunks of 24
        # - the same order of magnitude as the 5 x 5 grid that has always worked. Two
        # chunks per run fills a 48-hour window on the first run; anything older than that
        # (a long backfill) catches up over the next few runs, newest first.
        CHUNK, MAX_CHUNKS = 24, 2
        todo = missing[-CHUNK * MAX_CHUNKS:]
        fresh = {}
        for i in range(0, len(todo), CHUNK):
            for e in fetch_past(todo[i:i + CHUNK]):
                fresh[e["t"]] = e
        wanted = [fresh.get(w["t"], w) for w in wanted]
        left = len(missing) - len(todo)
        if left:
            print(f"  -> wake: {left} older hours left for the next run")

    payload = {"generated_utc": iso(now_utc()), "hours_back": WAKE_HOURS, "hours": wanted}
    write_json(WAKE, payload)
    withw = sum(1 for w in wanted if w.get("wind_ms") is not None)
    print(f"  -> wake: {len(wanted)} hours on the track, {withw} with weather")


# ------------------------------------------------------------------ where she is on the plan
#
# The same rule as the page, deliberately: a stay within PORT_NM of a listed port lasting at
# least PORT_DWELL_H, during which she averages under PORT_CALM_KN. Five miles covers an
# anchorage or a berth slightly off the position held for the port, and is wide enough that
# she also sails through it on the way past - the approaches to Lerwick are on the road to
# Dublin - so the dwell and the speed are both needed. `test_leg.py` runs this and the
# page's `voyageState()` over identical fixtures and fails if they ever answer differently.
PORT_NM = 5.0
PORT_DWELL_H = 2.5
PORT_CALM_KN = 2.0
PORT_REJOIN_H = 6.0


def port_stays(points: list, ports: list) -> list:
    """Every call she has actually made, in order, from her own track.

    Ports are identified by their INDEX on the route, never by name: this voyage ends where
    it began, so "Kristiansand" is both the first port and the nineteenth. Keyed by name,
    the very first morning alongside in August reads as having reached the last port of the
    voyage. `floor` is how far along the route she has been seen and the search never looks
    behind it, so the same quay means port 0 in August and port 18 next May. No two ports on
    this route are within five miles of each other, so nothing else is affected by it.
    """
    if not points or not ports:
        return []
    floor = 0

    def at(pt):
        nonlocal floor
        best, bd = -1, PORT_NM
        for i in range(floor, len(ports)):
            try:
                d = nm_between((pt["lat"], pt["lon"]), (ports[i]["lat"], ports[i]["lon"]))
            except (KeyError, TypeError):
                continue
            if d < bd:
                best, bd = i, d
        if best > floor:
            floor = best
        return best

    stays, prev = [], None
    for pt in points:
        if pt.get("lat") is None or pt.get("lon") is None or not pt.get("t"):
            continue
        pi = at(pt)
        if pi < 0:
            prev = None
            continue
        last = stays[-1] if stays else None
        t = parse_iso(pt["t"])
        if last and last["pi"] == pi and \
                (t - parse_iso(last["out"])).total_seconds() <= PORT_REJOIN_H * 3600:
            if prev:
                last["dist"] += nm_between((prev["lat"], prev["lon"]), (pt["lat"], pt["lon"]))
                last["span"] += (t - parse_iso(prev["t"])).total_seconds() / 3600
            last["out"] = pt["t"]
        else:
            stays.append({"pi": pi, "port": ports[pi]["name"],
                          "country": ports[pi].get("country"), "in": pt["t"],
                          "out": pt["t"], "dist": 0.0, "span": 0.0})
        prev = pt

    still = at(points[-1])
    out = []
    for i, v in enumerate(stays):
        if v["span"] < PORT_DWELL_H:
            continue
        if v["span"] > 0 and v["dist"] / v["span"] >= PORT_CALM_KN:
            continue                                  # she was passing through
        v["ended"] = not (i == len(stays) - 1 and still == v["pi"])
        out.append(v)
    return out


def lying_off_open(port: dict, when=None) -> bool:
    """Is this port's declared anchorage window open right now?

    A stay inside it means she is waiting OFF the port, not that she has called at it.
    Geometry cannot tell those apart here: Lerwick Roads is half a mile from the quay
    coordinate and the berth radius is eight tenths of a mile, so a ship lying to her
    anchor reads as alongside. On 4 September that turned into the page announcing the
    Lerwick call complete and setting the course for Dublin, five hundred and forty miles
    off, while she sat at anchor waiting for her berth on the sixth - and while the same
    page correctly said "at anchor" in the camera box.

    So a person's observation wins over half a mile of arithmetic, and it wins for exactly
    as long as they said it would.
    """
    st = (port or {}).get("lying_off") or {}
    if not st.get("from") or not st.get("until"):
        return False
    now = when or now_utc()
    try:
        if now < parse_iso(st["from"]):
            return False
        return now <= parse_iso(st["until"] + "T23:59:59Z")
    except Exception:
        return False


def voyage_state(ports: list, points: list | None = None, today: str | None = None) -> dict:
    """Which leg she is on: the track first, the calendar only where it cannot see.

    The plan is tentative and the page says so. Letting the calendar decide meant that at
    midnight on Lerwick's scheduled arrival date the whole forward projection swung to
    Dublin, 460 nm further on, whether or not she had docked - while the Voyage plan card
    said she was in Lerwick. Two cards on one screen disagreeing.
    """
    today = today or today_iso()
    ports = ports or []
    stays = port_stays(points or [], ports)
    last = None
    for v in stays:
        if last is None or v["pi"] >= last["pi"]:
            last = v

    def settle(i, ended, basis):
        return {"to": ports[i + 1] if i + 1 < len(ports) else None,
                "in_port": None if ended else ports[i],
                "done": i + 1 if ended else i,
                "basis": basis}

    if last:
        i = last["pi"]
        q = ports[i]
        # The declared anchorage is asked FIRST - both rules agree she is at this port, but
        # only the human note knows she is lying OFF it rather than alongside.
        # Declared anchorage: she is off this port, not through it.
        if lying_off_open(ports[i]):
            # She IS at this port, off it rather than in it - so in_port stays set and the
            # next port is this one, not the one after.
            return {"to": ports[i], "in_port": ports[i], "done": i, "basis": "declared"}
        # A call is not over until the day she is due to leave. port_stays will call a stay
        # ended on thin evidence - a drift outside the five-mile radius, a berth shift, or a
        # twelve-hour gap in AIS while she lies still - and on 4 September that sent the
        # course 542 miles to Dublin with her tied up in Lerwick until the 10th. The plan
        # knows when she leaves; evidence of her actually leaving still wins.
        newest = (points or [])[-1] if (points or []) else None
        gone = False
        if newest and q:
            try:
                off = nm_between((float(newest["lat"]), float(newest["lon"])),
                                 (float(q["lat"]), float(q["lon"])))
                # Three ways of being gone - see the same comment on the page, which this
                # mirrors. Ten miles out is gone whatever the speed: nothing lies at
                # anchor ten miles off a port. Outside the port radius and making way is
                # gone. Outside the port radius on or after the day the plan says she
                # sails is gone, because that is the day to believe it.
                #
                # It used to demand BOTH ten miles and a transmitted knot, and on
                # 10 September that held her in Lerwick after she had left: she sailed
                # inside a twelve-hour hole in the coverage and the first fix afterwards
                # was a bare satellite position 9.3 nm south of the quay, with no speed
                # in it at all.
                sailing_day = bool(q.get("depart") and today >= q["depart"])
                moving = float(newest.get("sog") or 0) > 1.0
                gone = (off > PORT_NM * 2
                        or (off > PORT_NM and (moving or sailing_day)))
            except Exception:
                gone = False
        # Only `ended` is overridden: "to" stays the NEXT port, so nothing else in the job
        # changes shape. The first attempt pointed "to" back at the port she was sitting
        # in, and three tests objected, correctly.
        if q.get("depart") and today <= q["depart"] and not gone and last["ended"]:
            out = settle(i, False, "in-port-until-depart")
            return out
        return settle(i, last["ended"], "track")

    # Nothing observed. Fall back to the calendar - but read the same shape out of it, so
    # the fallback cannot say she is alongside in Lerwick and also on her way to Lerwick.
    # A port counts as reached only once its arrival day has fully passed: on the morning
    # of the seventh, the plan claiming she is in Lerwick is a hope, not an observation.
    def end(q):
        return q.get("depart") or q.get("arrive") or ""

    i = -1
    for k, q in enumerate(ports):
        if q.get("arrive", "") < today:
            i = k
    if i < 0:
        return {"to": ports[0] if ports else None, "in_port": None, "done": 0,
                "basis": "plan"}
    # A date is a plan; a position is a fact. Without an observed stay the calendar alone
    # would call her "in port" from her arrival date onwards, wherever she actually is.
    far_off = False
    newest = (points or [])[-1] if (points or []) else None
    if newest:
        try:
            far_off = nm_between((float(newest["lat"]), float(newest["lon"])),
                                 (float(ports[i]["lat"]), float(ports[i]["lon"]))) > PORT_NM
        except Exception:
            far_off = False
    return settle(i, end(ports[i]) < today or far_off, "plan")


def next_port(ports: list, points: list | None = None) -> dict | None:
    return voyage_state(ports, points)["to"]


def _stay_left_h(here: dict) -> float:
    """Hours until the end of her departure day, or none left if it cannot be read."""
    try:
        return max(0.0, (parse_iso(here["depart"] + "T23:59:59Z")
                         - now_utc()).total_seconds() / 3600)
    except Exception:
        return 0.0


def build_ahead(lat: float, lon: float, speed_kn: float | None,
                track_points: list | None = None) -> None:
    """Write the route ahead - or, if that fails, make sure the old one stops being drawn.

    This wrapper exists because of one map, on 2 September 2026. She had lain at anchor off
    Lerwick since the 31st, and the page still showed the dashed route written on the 31st:
    a line running from beside her back out to seaward and in again, across Bressay.
    Nothing was wrong with the drawing code. The route had simply never been rewritten -
    the work below can fail for several honest reasons (no pace to walk at, no wind field,
    no way through the sea grid) and every one of them used to leave the last good route
    sitting on disk.

    A two-day-old forecast presented as a forecast is worse than no forecast, and the page
    cannot tell the difference unless the file says so. So: if a round produces no new
    route, the old one is taken out and the file restamped.

    That used to stop at the route, and on 29 October the rest of the file rotted in its
    place. She sailed from Funchal on the 28th, and from midnight the work below wrote
    nothing at all - every round, for fourteen hours, because nothing could route to
    Sevilla (see approach_waypoints: the port is forty-two miles up a river and its
    pilotage had been ruled out of bounds). The guard then read "no route in the old
    file, so nothing stale to take out" and returned - and the page spent those fourteen
    hours headed ON THE WAY TO FUNCHAL, with a weather ladder from the quay and NaN nm to
    run, about a ship a hundred and fifteen miles past the island.

    Two faults, and worth keeping apart: the routing one is why there was nothing to
    write, and this one is why what was already there kept being shown as though it were
    this morning's. Fixing the router alone would have left the trap set for the next
    port that cannot be reached.

    The route was never the only perishable thing in here. "to", the ladder and the
    holding note are all forecasts about where she will be. If this round could not say
    where she will be, none of them may stay.
    """
    before = read_json(AHEAD, {}) or {}
    # "Did this round write the file" is a question about the file, and the honest way to
    # ask it is to look at what is in it.
    #
    # The first version compared generated_utc, which is truncated to the second, so two
    # rounds in the same second looked identical and a good route was thrown away. The
    # second compared the modification time in nanoseconds, which is better until the
    # filesystem underneath has coarser resolution than that - and then two writes a
    # millisecond apart carry the same stamp and a good route is thrown away again. The
    # test suite runs that fast and caught it.
    #
    # The bytes cannot lie about this.
    was = AHEAD.read_bytes() if AHEAD.exists() else b""
    _build_ahead(lat, lon, speed_kn, track_points)
    if (AHEAD.read_bytes() if AHEAD.exists() else b"") != was:
        return                                    # a fresh round wrote a fresh file
    if not before:
        return                                    # there was never anything here
    write_json(AHEAD, {"generated_utc": iso(now_utc()), "route_cleared": True})
    print("* nothing to draw ahead this round - cleared the file rather than leave"
          " yesterday's forecast on the page")


def _build_ahead(lat: float, lon: float, speed_kn: float | None,
                 track_points: list | None = None) -> None:
    """The whole chain: route from here to the next port, then the weather on the way."""
    try:
        plan = read_json(DATA / "ports.json", {})
        port = next_port(plan.get("ports") or [], track_points)
        if not port:
            return
        # Inside the approaches there is no route worth drawing, and the file must SAY so
        # rather than be left as it was.
        #
        # On 2 September the map still carried the route written on 31 August: a dashed line
        # running from beside her back out to seaward and in again, over Bressay, describing
        # a passage she had already made. Nothing was wrong with the drawing. The file was
        # simply never rewritten, because the steps below need a pace and a ship at anchor
        # has none - so the last good route sat there for two days looking like a forecast.
        #
        # A stale file is worse than an empty one: the page cannot tell the difference
        # without being told. So when she is this close, the route is cleared and only the
        # weather ladder is kept - which is the part that still matters in port.
        # ...and no route onward while she is still alongside on this call.
        #
        # "Ruten som nå er satt til Dublin. De kan ikke skje før 10. sept." The route to
        # the next port is a forecast of a passage that has not begun. Drawn from a ship
        # tied up in Lerwick it is 542 miles of dashed line across Scotland's latitude,
        # and it zooms the whole map out to fit itself - which is how the camera section
        # and the harbour she is actually in disappeared off the top of the page.
        state = voyage_state(plan.get("ports") or [], track_points)
        here = state.get("in_port")
        holding = bool(here and here.get("depart") and today_iso() <= here["depart"])

        # ...but not through the last hours of the stay. By then the passage IS the
        # forecast, and the quay is not.
        #
        # The ladder in port deliberately stands still at the berth and runs only to the
        # end of her departure day. Written at 23:47 on the night before she sailed from
        # Funchal, that left twelve minutes of span - so the rungs came out as [0, 6] and
        # the whole card was one tile of wind over a quay she was about to leave.
        # "Værmelding for de neste dagene på turen." Quite.
        #
        # This branch exists to stop 542 miles of dashed line being drawn from a ship tied
        # up for another three weeks. Six hours before she sails it is not that line any
        # more - it is where she is going tonight.
        if holding and _stay_left_h(here) < AHEAD_LADDER[1]:
            print(f"  -> {here['name']}: {_stay_left_h(here):.1f} h of the stay left"
                  f" - forecasting the passage rather than the berth")
            holding = False
        near_nm = nm_between((lat, lon), (float(port["lat"]), float(port["lon"])))
        if holding or near_nm <= AHEAD_CLEAR_NM:
            # No route - and no forecast ladder strung out along one either.
            #
            # Clearing only the route was half a job. The ladder points had been worked out
            # along the old route to Dublin, and keeping them left a trail of circles from
            # Shetland down past the Hebrides to Ireland: the route removed, its shadow
            # still drawn. "Kun den stiplede linjen skal være igjen frem til 10. sept."
            #
            # So while she is holding, the ladder describes standing still: every hour of
            # it at the place she is, out to the day she sails. That is the forecast a
            # parent actually wants from a ship in port - the week she is having in Lerwick,
            # not the weather over a passage that has not begun.
            stay = here or port
            span = AHEAD_MAX_HOURS
            if here and here.get("depart"):
                span = max(float(AHEAD_LADDER[1]),
                           min(float(AHEAD_MAX_HOURS), _stay_left_h(here)))
            hrs = [h for h in AHEAD_LADDER if h <= span] or [AHEAD_LADDER[0]]
            still = [{"t": iso(now_utc() + timedelta(hours=h)), "hours": h,
                      "lat": round(lat, 4), "lon": round(lon, 4),
                      "where": "port" if holding else "sea"} for h in hrs]
            old = read_json(AHEAD, {}) or {}
            ladder = fetch_ahead(still)
            write_json(AHEAD, {
                "generated_utc": iso(now_utc()),
                "to": (stay or port)["name"],
                "country": (stay or port).get("country"),
                "holding_until": here.get("depart") if here else None,
                "near_nm": round(near_nm, 2),
                # `where` is set on the points above and carried through by fetch_ahead:
                # the page labels each forecast tile with it ("in Lerwick" rather than a
                # bare hour), and without it the tiles lose the one word that says she is
                # not at sea.
                "points": ladder,
                **getattr(ladder, "meta", {}),
            })
            print("* " + (f"alongside in {here['name']} until {here['depart']}"
                           if holding else
                           f"she is {near_nm:.1f} nm off {port['name']}")
                  + f" - no route, and the {len(still)}-point ladder stays where she is"
                  + (" (was strung out to " + str(old.get("to")) + ")"
                     if old.get("route") else ""))
            return
        # The route she is drawn along is the SAILING COURSE, not a line ruled to the port.
        # A square rigger cannot point within about 58 degrees of the wind, so the straight
        # line was never a route she could take, and having both on the map meant two
        # forward projections disagreeing with each other. build_course runs first and
        # writes the isochrone route; this walks along it. sea_route stays as the fallback
        # for when the router has no wind field or cannot find a way through.
        # Worked out before either branch, because both of them want it: the sailing
        # course to hand its last leg to, and the A* search to aim at.
        approach = approach_waypoints(port, (lat, lon))
        goal_pt = (float(port["lat"]), float(port["lon"]))
        course = read_json(COURSE, {}) or {}
        cpts = course.get("points") or []
        route, route_basis = None, "direct"
        # ...unless she is motoring, in which case the tacks are a fiction. See
        # under_engine: she transmits the status herself, so this is read, not guessed.
        # The course is still worked out either way, because the direct line is not always
        # available - see the fallback below - and no line at all is the worst of the three.
        motoring = under_engine(track_points)
        if motoring:
            print("  -> nav status says under engine; preferring the direct route"
                  " to a sailing course she is not steering")
        course_route = None
        if (course.get("to") == port["name"] and len(cpts) >= 2
                and course.get("generated_utc")):
            try:
                age_h = (now_utc() - parse_iso(course["generated_utc"])).total_seconds() / 3600
            except Exception:
                age_h = 999
            if age_h < 6:
                course_route = [(float(q["lat"]), float(q["lon"])) for q in cpts]
                # It starts where she was when the router ran; pin it to where she is now.
                course_route[0] = (lat, lon)

                # ...and then the same question we ask of every other line: does it go
                # over land. The isochrone search itself only ever steps to cells the
                # mask calls sea, so the body of the course is sound - but when the
                # search runs out of forecast before it reaches the port, the goal is
                # appended to the end regardless, and that last leg is not a course at
                # all. To Dublin on 6 September it was 127 miles across Northern Ireland.
                #
                # Falling back rather than truncating: the A* route below is checked leg
                # by leg and walks in along the plan's own approach waypoints, so it is
                # a line we can stand behind. A course with a lie on the end of it is not.
                over = line_over_land(course_route,
                                      free=((lat, lon),
                                            (float(port["lat"]), float(port["lon"]))))
                if over is not None and over == len(course_route) - 1 and approach:
                    # ...with one exception, and it is the common case for a river port.
                    #
                    # When the ONLY bad leg is the last one, the course is not lying: it
                    # simply stopped where the forecast stopped, and the goal was pinned
                    # on after. Discarding fifty-seven honest legs of tacking because of
                    # that one appended hop meant drawing a ruled line in place of the
                    # course she is actually sailing. So hand the last leg to the
                    # pilotage, which is the thing that knows the way in.
                    short_nm = nm_between(course_route[-2], goal_pt)
                    course_route = course_route[:-1] + approach + [goal_pt]
                    print(f"  -> the sailing course stops {short_nm:.0f} nm short of"
                          f" {port['name']} - walking the rest in along"
                          f" {len(approach)} approach waypoint(s)")
                elif over is not None:
                    print(f"  ! the sailing course to {port['name']} runs over land on leg"
                          f" {over} of {len(course_route) - 1} - falling back to the sea"
                          " route", file=sys.stderr)
                    course_route = None
        if course_route and not motoring:
            route, route_basis = course_route, "course"
        if route is None:
            # The fallback line needs the same pilotage the sailing course gets, and for the
            # same reason. A* snaps the goal to the nearest navigable cell - the sea mask
            # keeps six kilometres clear of land, so that cell is well offshore - and then
            # the hop from it to the quay is appended unchecked. Coming at Lerwick from the
            # north-east that hop goes straight over Bressay, and on 30 August it did:
            # ahead.json drew her position, the 60.10/-1.00 waypoint, then the quay, with
            # the island in between. This matters most exactly when it went wrong, because
            # inside fifteen miles build_course stops writing a course at all and this line
            # is the only one left on the map.
            #
            # So: aim the search at the first approach waypoint and walk the rest of the
            # way in along the waypoints somebody already chose, in the plan's own order.
            head = sea_route((lat, lon), approach[0] if approach else goal_pt)

            # Check the SEARCHED part, and only that part. sea_route appends its goal to
            # the end of the A* path without checking the hop to it - the sea mask keeps
            # six kilometres clear of land, so the last navigable cell can be a long way
            # off and on the wrong side of an island. That hop is what drew a line over
            # Bressay.
            #
            # The approach waypoints below are NOT checked, deliberately. They are pilotage
            # somebody chose by hand for exactly the water this grid cannot represent:
            # Lerwick Sound is about a kilometre wide against a six-kilometre mask, and the
            # leg between the two approach marks passes through a cell the mask calls land
            # or sea depending on which side of a boundary a sample happens to land.
            # Checking them would throw away the only line that is actually right.
            if head and len(head) > 1 and sea_grid():
                import sailrouter as SR
                at_sea = lambda la, lo: (lambda c: bool(c) and _is_sea(*c))(_cell(la, lo))
                bad = next((k for k in range(1, len(head))
                            if not SR.leg_clear(head[k - 1], head[k], at_sea,
                                                free_from=(lat, lon))), None)
                if bad is not None:
                    print(f"  ! the route to the approach crosses land on leg {bad}"
                          f" - not drawing a line", file=sys.stderr)
                    head = None

            if approach:
                route = ((head[:-1] if len(head) > 1 else [(lat, lon)]) + approach + [goal_pt]
                         if head else None)
            else:
                route = head
        # Motoring is a reason to prefer the direct line, not a reason to draw nothing. The
        # A* fallback fails on some legs - from the Irish Sea to St. Malo it cannot find a
        # way round Cornwall through a six-kilometre mask - and an empty map is worse than a
        # line the tooltip explains. So: keep the course, and say she is not steering it.
        if (not route or len(route) < 2) and course_route and len(course_route) > 1:
            print("  ! no direct route to draw while she motors - keeping the sailing"
                  " course, labelled as one she is not steering", file=sys.stderr)
            route, route_basis = course_route, "course"
        if not route or len(route) < 2:
            print("  ! could not route to the next port", file=sys.stderr)
            return

        # Last gate, whichever branch drew it. A dashed line over a county is worse than
        # no line: everybody can see it is wrong, and it makes them doubt the parts that
        # are right.
        # ...as far as the pilotage, and no further. The waypoints somebody chose by hand
        # are deliberately not judged by a six-kilometre mask - the reasoning is in the A*
        # branch above - and the forty-two miles of the Guadalquivir below Sevilla is water
        # a mask that size cannot see at all. Judging it would condemn the only line that
        # is right, which is exactly what it did until this was written.
        judged = route
        if approach:
            try:
                judged = route[:route.index(approach[0]) + 1]
            except ValueError:
                pass
        over = line_over_land(judged, free=((lat, lon),
                                            (float(port["lat"]), float(port["lon"]))))
        if over is not None:
            print(f"  ! the {route_basis} route to {port['name']} still runs over land on"
                  f" leg {over} - drawing no route at all", file=sys.stderr)
            return

        legs = sum(nm_between(route[i - 1], route[i]) for i in range(1, len(route)))

        # How fast to assume she covers the route. Neither of the obvious answers works.
        # Her speed through the water is far too fast - she beats to windward and runs sail
        # drills, so at 7 knots she would "arrive" at Lerwick in a day and a half when the
        # plan says eleven. Spreading the distance across the days until she is due, which
        # is what this did before, is far too slow: 250 nm over 11 days is 0.9 knots, so
        # six hours ahead put her five miles on while she was in fact making forty.
        #
        # What the near term actually wants is the rate she is making good on the port,
        # measured from her own track. What the far term wants is the plan. pace_along
        # eases from the first to the second.
        # The ceiling is what this ship can do, not what she happens to be doing this
        # minute. Using her current speed over the ground as the cap threw away a measured
        # day of good progress whenever she was briefly slow.
        cruise = PACE_MAX_KN
        target = (port["lat"], port["lon"])

        # A day is the window, not six hours. Six was the shortest one that showed progress,
        # on the reasoning that the near-term marker is what a reader is asking about - but a
        # square rigger on a cross tack makes almost nothing good for hours at a time, so the
        # six-hour figure collapsed to nearly zero and the first waypoint stopped moving.
        # Twenty-four hours spans a whole tack cycle and holds still while she works to
        # windward. Longer windows only come in if a day of her track shows no net progress
        # at all; the short ones only if the leg is younger than that.
        vmg, vmg_window = None, None
        for window in (24, 48, 72, 12, 6):
            got = made_good_kn(track_points or [], target, window)
            if got is not None and got > 0.1:
                vmg, vmg_window = got, window
                break
        due_utc, sails_at = None, now_utc()

        # If she is alongside somewhere, the passage has not begun: the clock starts when
        # she sails, not now. Otherwise pacing a leg that starts in three weeks would
        # spread it over the weeks in port too and creep along at half a knot.
        # Alongside according to her track, not to the calendar - she can be a day late in
        # or a day late out, and the projection has to start when she actually sails.
        in_port = voyage_state(plan.get("ports") or [], track_points)["in_port"]
        if in_port:
            try:
                sails_at = max(now_utc(), parse_iso(in_port["depart"] + "T12:00:00Z"))
            except Exception:
                pass

        plan_h = None
        if port.get("arrive"):
            try:
                due = parse_iso(port["arrive"] + "T12:00:00Z")
                passage_h = (due - sails_at).total_seconds() / 3600
                if passage_h > 1:
                    plan_h, due_utc = passage_h, iso(due)
            except Exception:
                pass

        # The rate is held for exactly the span it was measured over, so "her last day"
        # really becomes "her next day".
        # Made good is progress towards the PORT. The route she is drawn along is longer
        # than that, because she tacks: closing 338 nm of gap can mean sailing 410 nm of
        # water. Pacing a 410 nm route at a 3.6 kn made-good rate would creep. Scale it by
        # how much longer the route is than the gap it closes, and the two agree again.
        direct_nm = nm_between((lat, lon), target)
        winding = max(1.0, min(3.0, legs / direct_nm)) if direct_nm > 1 else 1.0
        vmg_route = None if vmg is None else vmg * winding

        # The speed she reports comes first, when there is a fresh one: see reported_rate.
        # It is already along the route, so it is not scaled by the winding.
        reported = reported_rate(track_points, route)
        if reported and reported["kn"] > 0.1:
            distance_at, basis, near_kn = pace_along(legs, reported["kn"], plan_h,
                                                    cruise * winding, hold_h=REPORTED_HOLD_H,
                                                    source="reported")
        else:
            reported = None
            distance_at, basis, near_kn = pace_along(legs, vmg_route, plan_h, cruise * winding,
                                                    hold_h=float(vmg_window or 24))
        wait_h = max(0.0, (sails_at - now_utc()).total_seconds() / 3600)

        # When she gets there, solved from the pace itself. This has to be searched well
        # past the forecast horizon: the Lerwick leg is eleven days and the models answer
        # for seven, and an eta capped at the forecast horizon would have claimed she
        # arrives four days early.
        horizon = int(max(AHEAD_MAX_HOURS, plan_h or 0) + 48)
        eta_h = horizon
        for h in range(1, horizon + 1):
            if distance_at(h) >= legs:
                eta_h = h
                break
        # The ladder runs as far as the weather models will answer for, and no longer stops
        # at her arrival: the hours after she gets there are spent at the quay, and the
        # forecast for those is the one a family reads on a Wednesday to know what kind of
        # week she is having. eta_h is still worked out - the card uses it - but it no
        # longer truncates the ladder.
        hours = [h for h in AHEAD_LADDER if h <= AHEAD_MAX_HOURS]
        if not hours:
            hours = [AHEAD_LADDER[0]]
        points = positions_ahead(route, distance_at, hours, wait_h)
        done = {q["hours"] for q in points}
        points += positions_after_arrival(port, plan.get("ports") or [],
                                          [h for h in hours if h not in done])
        points.sort(key=lambda q: q["hours"])
        ahead = fetch_ahead(points)
        write_json(AHEAD, {
            "generated_utc": iso(now_utc()),
            "to": port["name"], "country": port.get("country"),
            "distance_nm": round(legs, 1),
            "direct_nm": round(direct_nm, 1),
            "route_basis": route_basis,           # "course" = the sailing course, not a line
            "under_engine": motoring,             # True/False as she transmits it, None unsaid
            "winding": round(winding, 2),         # route length / the gap it closes
            "tacks": course.get("tacks") if route_basis == "course" else None,
            "speed_kn": round(near_kn, 1),        # the rate the next few hours are drawn at
            "vmg_kn": None if vmg is None else round(vmg, 2),
            "vmg_window_h": vmg_window,           # measured over her last N hours
            "vmg_hold_h": None if vmg is None else float(vmg_window or 24),
            "pace_basis": basis,
            "reported": None if not reported else {
                "kn": round(reported["kn"], 1), "sog": reported["sog"], "cog": reported["cog"],
                "t": reported["t"], "by": reported["by"], "hold_h": REPORTED_HOLD_H},
            "due_utc": due_utc,
            "eta_utc": iso(now_utc() + timedelta(hours=wait_h + eta_h)),
            "route": [[round(a, 4), round(b, 4)] for a, b in route],
            "points": ahead,
            **getattr(ahead, "meta", {}),
        })
        vmg_note = (f"making good {vmg:.2f} kn on it over her last {vmg_window} h"
                    if vmg is not None else "no usable made-good rate in the track")
        print(f"  -> route to {port['name']} along the {route_basis}: {legs:.0f} nm "
              f"({direct_nm:.0f} nm direct, {winding:.2f}x), {vmg_note}; "
              f"pace = {basis}; 6 h ahead is {distance_at(6):.1f} nm along, "
              f"24 h is {distance_at(24):.1f} nm; {len(ahead)} forecast points")
    except Exception as exc:
        print(f"  ! weather ahead failed: {exc}", file=sys.stderr)


def build_polar() -> None:
    """Fold the last window of sailing into her measured polar.

    Cheap: it reads the wake the job has already fetched, skips every hour it has counted
    before, and writes a file of counts. No network, no extra API calls.
    """
    try:
        import polar as PL
    except ImportError as exc:
        print(f"  ! polar not importable: {exc}", file=sys.stderr)
        return
    try:
        hours = (read_json(WAKE, {}) or {}).get("hours") or []
        if not hours:
            return
        learned = PL.learn(hours, read_json(POLAR, None))
        learned["generated_utc"] = iso(now_utc())
        useful = PL.summary(learned)
        learned["bins_with_enough"] = len(useful)
        write_json(POLAR, learned)
        print(f"  -> polar: +{learned['added_last_run']} sailing hours "
              f"(skipped {learned['skipped_last_run']}), {learned['samples']} in total, "
              f"{len(useful)} bins now solid enough to steer by")
    except Exception as exc:
        print(f"  ! polar failed: {exc}", file=sys.stderr)


# --------------------------------------------------------- the course she would sail
# The dashed route to the next port assumes she closes on it steadily. She does not: she
# cannot point within about 58 degrees of the wind, so on a headwind leg she has to beat,
# and where the tacks fall depends on the forecast. This works that out.

# How near a port one of its waypoints has to be to count as part of the approach
# rather than part of the ocean crossing before it.
APPROACH_NM = float(os.environ.get("APPROACH_NM", "30"))
# How much longer than the straight line a run in through the plan's waypoints may be
# before it stops being an approach and becomes a detour. See approach_waypoints.
DETOUR_MAX = float(os.environ.get("DETOUR_MAX", "1.4"))
DETOUR_SLACK_NM = float(os.environ.get("DETOUR_SLACK_NM", "3"))


def approach_waypoints(port: dict, frm: tuple) -> list:
    """The port's pilotage waypoints for the run in, judged from where she actually is.

    The trailing waypoints of a port's list are the approach; the ones before them are the
    ocean crossing and none of the router's business. That much is only a distance test.

    The second test is newer, and Madeira wrote it. Funchal's waypoints run down the EAST
    side of the island, because that is the way the plan had her coming. On 19 October she
    came round the north-west corner instead, under sail, three days early - and the route
    drew her back east around the whole island to pick up a waypoint she had already passed
    the far side of. Fifty-one miles of dashed line to cover nineteen. No one would steer
    that, and no parent reading the map should be shown it.

    A waypoint is pilotage for ONE direction of arrival. Reached from somewhere else it is
    not an approach, it is a detour. So a waypoint is kept only if going via it is not
    appreciably further than going straight at the port; otherwise it is dropped and the
    router, which checks the land mask leg by leg, finds its own way in.
    """
    goal = (float(port["lat"]), float(port["lon"]))
    # The third test is a number, and the number belongs to the PORT.
    #
    # Thirty miles is the right reach for a harbour on the coast. Sevilla is forty-two
    # miles up the Guadalquivir, and the one approach mark anybody wrote for this passage
    # sits at the river mouth - so the constant ruled that mark out as "ocean crossing,
    # none of the router's business", and left the search aiming at a quay fifty miles
    # inland. It snapped the goal to the nearest sea cell, which was the mouth, appended
    # the quay unchecked, and every land test from here to Spain threw the whole line
    # away. Both branches failed on the same leg for the same reason, and the forecast
    # card froze on its way to a port nothing could route to.
    reach = float(port.get("approach_nm") or APPROACH_NM)
    near = []
    for w in reversed(port.get("waypoints") or []):
        p = (float(w[0]), float(w[1]))
        if nm_between(p, goal) > reach:
            break
        near.append(p)
    near.reverse()
    if not near:
        return []

    # ...unless the port says its approach is the only way in. Fernando de Noronha's
    # anchorage is on the north side with Ilha Rata off the north-east tip: from the east,
    # where she comes from, the short way is over the island, so the run in round the north
    # will always look like a detour, and dropping it drew her across the land.
    if port.get("approach_always"):
        return near
    direct = nm_between(frm, goal)
    allowed = max(direct * DETOUR_MAX, direct + DETOUR_SLACK_NM)
    kept = [p for p in near if nm_between(frm, p) + nm_between(p, goal) <= allowed]
    if len(kept) != len(near):
        print(f"  -> {port['name']}: dropped {len(near) - len(kept)} of {len(near)} approach"
              f" waypoints - from where she is they are a detour, not a run in")
    return kept
COURSE_MAX_HOURS = float(os.environ.get("COURSE_MAX_HOURS", "168"))
COURSE_STEP_H = float(os.environ.get("COURSE_STEP_H", "3"))


def build_course(lat: float, lon: float, points: list | None = None,
                 cog: float | None = None, sog: float | None = None) -> None:
    try:
        import sailrouter as SR
    except ImportError as exc:
        print(f"  ! sailrouter not importable: {exc}", file=sys.stderr)
        return
    try:
        import polar as PL
        stored = read_json(POLAR, None)
        if stored:
            table = PL.blended_table(stored, SR.builtin_speed)
            if table.learned_bins:
                SR.use_learned_polar(table)
                print(f"  -> course: steering by {table.learned_bins} measured wind angles, "
                      f"the rest from the built-in polar")
    except Exception as exc:
        print(f"  ! learned polar not used: {exc}", file=sys.stderr)
    try:
        plan = read_json(DATA / "ports.json", {})
        ports = plan.get("ports") or []
        port = next_port(ports, points)
        if not port:
            return

        start, goal = (lat, lon), (float(port["lat"]), float(port["lon"]))
        direct = nm_between(start, goal)
        if direct < 15:
            write_json(COURSE, {"generated_utc": iso(now_utc()), "to": port["name"],
                                "note": "already within 15 nm of the port", "points": []})
            return

        # She sails when she sails: if alongside, the passage starts at her departure.
        depart = now_utc()
        here = voyage_state(ports, points)["in_port"]
        if here and here.get("depart"):
            try:
                depart = max(depart, parse_iso(here["depart"] + "T12:00:00Z"))
            except Exception:
                pass

        # How long the plan allows, for the comparison that is the interesting part.
        plan_hours = None
        if port.get("arrive"):
            try:
                plan_hours = round(
                    (parse_iso(port["arrive"] + "T12:00:00Z") - depart).total_seconds() / 3600, 1)
            except Exception:
                pass

        pad = max(1.5, direct / 120)
        box = (min(start[0], goal[0]) - pad, max(start[0], goal[0]) + pad,
               min(start[1], goal[1]) - pad, max(start[1], goal[1]) + pad)
        horizon = int(min(COURSE_MAX_HOURS, (plan_hours or COURSE_MAX_HOURS) + 24))
        field = SR.WindField.fetch(box, depart, horizon, get_json)
        if not field:
            print("  ! no wind field for the course estimate", file=sys.stderr)
            return

        # The current on the same lattice. Without it the router had her sailing in still
        # water, and near the equator the South Equatorial Current sets west at up to a
        # knot and a half - which is why she kept her easting on 21 December 2026 while
        # the drawn line went south-west. No current is no reason to draw no course.
        try:
            current = SR.CurrentField.fetch_like(field, depart, horizon, get_json)
        except Exception as exc:
            print(f"  ! no ocean current for the course ({exc})", file=sys.stderr)
            current = None
        if current is None:
            print("  ! no ocean current for the course - routing in still water")

        # Near her, steer by the map's own fine wind grid; see GridField. It is only taken
        # if it is centred somewhere near where she is now - an old grid left from a port
        # call would be someone else's weather.
        fine = SR.GridField.from_json(read_json(WIND, None))
        if fine and fine.lat_lo <= lat <= fine.lat_hi and fine.lon_lo <= lon <= fine.lon_hi:
            field = SR.BlendedField(field, fine)
            print(f"  -> course: fine wind grid near her ({len(fine.cells)} points, "
                  f"{fine.spacing:.2f}° apart), the coarse field beyond")
        else:
            fine = None

        sea_grid()                                # make sure the bitmap is loaded

        # The land mask keeps a 6 km clearance, so her actual position in or near a
        # harbour often falls inside it. That is a property of the mask, not a mistake
        # about where she is: the router only ever tests positions it is proposing to
        # sail to, and the start is exempt because she is demonstrably afloat there.
        def is_sea(la, lo):
            cell = _cell(la, lo)
            return True if cell is None else _is_sea(*cell)

        # The port's own approach waypoints, for the run in. Only the trailing ones that
        # are genuinely near the port: the same list also carries the ocean waypoints for
        # the whole leg, which are hundreds of miles away and none of the router's business.
        approach = approach_waypoints(port, start)

        # Sail to the sea entrance, then walk the rest in. See _unwind in sailrouter.
        router_goal = approach[0] if approach else goal
        # The run in starts AT the sea entrance. It used to start at the waypoint after it,
        # on the reasoning that the search had been aimed there - but the search stops
        # anywhere within twelve miles of it, and on 27 December 2026 that was north-east
        # of Fernando de Noronha with the anchorage south-west: skipping the entrance drew
        # the last miles straight over Ilha Rata. _unwind drops a leg shorter than 0.3 nm,
        # so when the search did end on the entrance this costs nothing.
        run_in = (approach + [goal]) if approach else None
        # Her course over ground now, so the router starts her on the side she is on
        # rather than wearing round at once. Only while she is under way at sea: in port,
        # or drifting, a cog says nothing about which tack she will leave on.
        course_now = None
        if cog is not None and (sog or 0) >= 2 and not here and depart <= now_utc():
            course_now = float(cog)
        route = SR.isochrone_route(start, router_goal, depart, field, is_sea=is_sea,
                                  step_h=COURSE_STEP_H, max_hours=horizon,
                                  approach=run_in, course_now=course_now,
                                  current=current)
        if not route or len(route.get("points") or []) < 2:
            print("  ! could not work out a sailing course", file=sys.stderr)
            return

        pts = route["points"]
        winds = [p["tws"] for p in pts if p.get("tws") is not None]
        payload = {
            "generated_utc": iso(now_utc()),
            "to": port["name"],
            "depart_utc": iso(depart),
            "reached": bool(route.get("reached")),
            "hours": route["hours"],
            "plan_hours": plan_hours,
            "direct_nm": round(direct, 1),
            "sailed_nm": round(sum(nm_between((pts[i-1]["lat"], pts[i-1]["lon"]),
                                              (pts[i]["lat"], pts[i]["lon"]))
                                   for i in range(1, len(pts))), 1),
            "tacks": route["tacks"],
            "wind_kn": {"min": round(min(winds), 1), "max": round(max(winds), 1)} if winds else None,
            "current": current is not None,       # False: routed in still water
            "fine_wind": fine is not None,        # the map's wind grid near her, see GridField
            "engine_hours": round(sum(1 for p in pts if p.get("engine")) * COURSE_STEP_H, 1),
            "points": pts,
        }
        write_json(COURSE, payload)
        verdict = "arrives" if route.get("reached") else "runs out of forecast"
        extra = ""
        if plan_hours and route.get("reached"):
            extra = f", plan allows {plan_hours:.0f} h"
        print(f"  -> sailing course to {port['name']}: {verdict} in {route['hours']:.0f} h"
              f"{extra}, {len(route['tacks'])} tacks over {payload['sailed_nm']:.0f} nm "
              f"({payload['direct_nm']:.0f} nm direct)"
              + ("" if current else ", no current")
              + (f", {payload['engine_hours']:.0f} h under engine" if payload["engine_hours"] else ""))
    except Exception as exc:
        print(f"  ! course estimate failed: {exc}", file=sys.stderr)


# ------------------------------------------------------------------ event log
# A tracking site's "Manoeuvring" and "Destination changed" lines are not messages the
# ship sends - they are that site's reading of two AIS fields: the navigational status in
# every position report, and the voyage block the crew fill in by hand. We receive both,
# so we can derive the same log ourselves, and name things more usefully than a generic
# "manoeuvring": for a full-rigged ship, engine versus sail is the interesting change.

NAV_STATUS = {
    0: "Under way using engine",
    1: "At anchor",
    2: "Not under command",
    3: "Restricted manoeuvrability",
    4: "Constrained by draught",
    5: "Moored",
    6: "Aground",
    7: "Engaged in fishing",
    8: "Under way under sail",
    11: "Under tow astern",
    12: "Under tow alongside",
    14: "Distress signal (AIS-SART)",
    15: "Status not reported",
}
SILENCE_HOURS = float(os.environ.get("SILENCE_HOURS", "6"))


# --------------------------------------------------- satellite passes that saw her
# Searched at most once an hour: the catalogues only gain a scene every few hours, and
# each search is two HTTP calls we have no reason to repeat every round.

ORBIT_EVERY_MIN = float(os.environ.get("ORBIT_EVERY_MIN", "55"))


def build_portdays() -> None:
    """Forecast for the stay and the exchange rate, for the port she is nearly at - see
    portdays.py. Two small calls at most, and only in the days around a port call."""
    try:
        import portdays
        portdays.DATA = DATA
        portdays.refresh()
    except Exception as exc:
        print(f"  ! portdays failed ({type(exc).__name__}: {exc}) - keeping what we had",
              file=sys.stderr)


def build_routewx(lat: float, lon: float, points: list) -> None:
    """Wind and rain along her wake and on to the next port, for the colours on the map -
    see routewx.py. Some 300 points every six hours, or at once when the next port changes."""
    try:
        import routewx
        plan = read_json(DATA / "ports.json", {}) or {}
        port = next_port(plan.get("ports") or [], points)
        if not port:
            return
        since = now_utc() - timedelta(hours=routewx.PAST_H)
        wake = []
        for q in points or []:
            try:
                if parse_iso(q["t"]) >= since and q.get("lat") is not None:
                    wake.append((float(q["lat"]), float(q["lon"])))
            except (KeyError, ValueError, TypeError):
                continue
        wake = wake[::max(1, len(wake) // 40)]
        goal = (float(port["lat"]), float(port["lon"]))
        ahead = sea_route((lat, lon), goal) or [(lat, lon), goal]
        path = wake + [(lat, lon)] + [tuple(p) for p in ahead]
        old = read_json(DATA / "routewx.json", None)
        new = routewx.refresh(path, port["name"], now_utc(), old, get_json)
        if new:
            write_json(DATA / "routewx.json", new, compact=True)
    except Exception as exc:
        print(f"  ! route weather failed ({type(exc).__name__}: {exc}) - keeping what we had",
              file=sys.stderr)


def build_orbit(points: list) -> None:
    try:
        import orbithunter
    except ImportError as exc:
        print(f"  ! orbithunter not importable: {exc}", file=sys.stderr)
        return
    try:
        stored = read_json(ORBIT, {}) or {}
        last = stored.get("generated_utc")
        if last:
            try:
                if (now_utc() - parse_iso(last)).total_seconds() / 60 < ORBIT_EVERY_MIN:
                    return
            except Exception:
                pass
        # There used to be a land_span() walk here, widening a panel until the land mask
        # found a coastline. It served the wide NASA weather panel, which is gone - the
        # Satellite button on the map showed the same data - so the walk went with it.
        hits = orbithunter.hunt(points, position_at, iso, parse_iso,
                                known=stored.get("hits") or [])
        write_json(ORBIT, {"generated_utc": iso(now_utc()), "hits": hits})
        shot = [h for h in hits if h.get("cog")]
        print(f"  -> orbit: {len(hits)} passes on record, {len(shot)} with a picture we can show")
    except Exception as exc:
        print(f"  ! orbit search failed: {exc}", file=sys.stderr)


# ----------------------------------------------------------------------- main


SHORE_DIR = ROOT / "images" / "shore"
SHORE = DATA / "shore.json"
SHORE_MAX_KB = 700          # most of these families read the page on mobile data
SHORE_MAX_PX = 1600         # wider than any phone, and plenty to see a ship in


def shrink_frame(path: Path) -> Path:
    """Bring an oversized frame down to something a phone can afford, in place.

    The snapshot button on the webcam player saves PNG, and a 1080p PNG is about two
    megabytes. Seventy-two families, most of them on a phone, should not each
    download two megabytes to see one picture of a ship - and Christer should not have to
    re-export every frame by hand either, because that is the work the drop-in folder
    exists to remove.

    So: same picture, sensible size. PNG becomes JPEG, and the original is dropped once the
    smaller file is written, since keeping both would show the same frame twice. Quality
    steps down only as far as it must. If Pillow is not installed the file is left exactly
    as it is and the caller warns instead - a big picture is a nuisance, a broken one is a
    lie about the ship.
    """
    try:
        from PIL import Image
    except Exception:
        return path
    if path.stat().st_size // 1024 <= SHORE_MAX_KB:
        return path
    try:
        with Image.open(path) as raw:
            im = raw.convert("RGB")
    except Exception as exc:
        print(f"  ! could not read {path.name} to shrink it: {exc}")
        return path
    out = path.with_suffix(".jpg")
    if out.exists() and out != path:
        out = path.with_name(path.stem + "-web.jpg")
    was = path.stat().st_size // 1024
    for width, quality in ((SHORE_MAX_PX, 85), (SHORE_MAX_PX, 78), (1400, 75), (1200, 70)):
        pic = im
        if pic.width > width:
            pic = im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)
        pic.save(out, "JPEG", quality=quality, optimize=True, progressive=True)
        if out.stat().st_size // 1024 <= SHORE_MAX_KB:
            break
    now = out.stat().st_size // 1024
    if out != path:
        if now < was:
            path.unlink()
        else:
            out.unlink()                      # shrinking made it worse; keep the original
            return path
    print(f"* shrank {path.name} from {was} kB to {now} kB ({out.name})")
    return out


# Accents are folded rather than treated as punctuation, and the result is plain ASCII.
#
# Two reasons, and both were bugs. Matching: Shetland Webcams call the camera "Fjara
# SeaLevel Cam" with a ring over the a, and a filename anybody types says "fjara" - without
# folding, the ring acted as a separator, the camera slugged to "fjar", and a correctly
# named frame was published with no link to the camera that took it. Naming: the job builds
# filenames from the same names, and it wrote "2026-08-31-2031-fjara.jpg" with the ring
# still in it - a non-ASCII path in an <img src>, which is a percent-encoding argument
# waiting to happen on somebody's phone. Norwegian names on a Norwegian voyage: this is the
# common case here, not the exotic one.
FOLD = {"\u00e6": "ae", "\u00f8": "o", "\u00e5": "a", "\u00fc": "u", "\u00df": "ss",
        "\u0153": "oe", "\u00f0": "d", "\u00fe": "th", "\u0142": "l"}


def ascii_slug(text: str) -> str:
    flat = unicodedata.normalize("NFKD", (text or "").lower())
    keep = []
    for ch in flat:
        if unicodedata.combining(ch):
            continue                           # the ring, the acute, the umlaut: dropped
        ch = FOLD.get(ch, ch)
        keep.append(ch if ch.isalnum() and ch.isascii() else "-")
    return "-".join(p for p in "".join(keep).split("-") if p)


PENDING_DIR = SHORE_DIR / "pending"
PENDING = DATA / "pending.json"
CAPTURE_NM = 9.0            # the same "inside the approaches" figure the page uses
CAPTURE_EVERY_S = 300       # a frame from each camera every five minutes
CAPTURE_MAX_ROUND = 24      # ...and never more than this many in one round of the job
CAPTURE_CLOSING_KN = 1.0    # coming in: a ship being warped onto a quay still counts
CAPTURE_LEAVING_KN = 2.5    # going out: above anything a tide can do to her at anchor
CAPTURE_ALONGSIDE_NM = 1.5  # inside this the quay cameras see her; outside, the entrance ones
# Inshore, a long silence is a hole in the track and not a straight line. See mark_gaps.
INSHORE_GAP_MIN = float(os.environ.get("INSHORE_GAP_MIN", "45"))
PENDING_MAX = 240           # if nobody reviews them, stop growing rather than fill the repo


def closing_made_good(points: list, target: tuple) -> float | None:
    """Knots she is making good ON `target`, from her own last two fixes.

    Positive is closing, negative is standing out. This needs no transmitted speed and no
    transmitted course, which is the whole point: it is worked out from two positions, and
    two positions are the one thing every source gives us.

    It is also the quantity the capture rule actually wants. Her speed through the water
    resolved onto a bearing is an approximation of this; this is the thing itself.
    """
    pts = [q for q in (points or []) if q.get("lat") is not None]
    if len(pts) < 2:
        return None
    a, b = pts[-2], pts[-1]
    try:
        hours = (parse_iso(b["t"]) - parse_iso(a["t"])).total_seconds() / 3600
    except Exception:
        return None
    if not 1 / 60 <= hours <= 24:
        return None
    off_a = nm_between((float(a["lat"]), float(a["lon"])), target)
    off_b = nm_between((float(b["lat"]), float(b["lon"])), target)
    return (off_a - off_b) / hours


def cam_off(site: dict, here: tuple, cams: list) -> float:
    """How far she is from the nearest lens that can be grabbed - not from the harbour it
    is filed under.

    Sanlúcar's camera watches the mouth of the Guadalquivir. The quay in Sevilla is fifty
    miles up the river from it, and this used to measure the fifty against a nine-mile
    reach, so the only camera on the whole river could never have taken a frame - on the
    one passage where a club has given us written permission to keep the pictures.

    It is the Porto Moniz mistake of 19 October, in the capture path this time: a distance
    to the port standing in for a distance to the lens. Where no camera says where it is,
    the port still answers, which is every camera but Funchal's and these two.
    """
    placed = [c for c in cams if c.get("lat") is not None and c.get("lon") is not None]
    if placed:
        return min(nm_between(here, (float(c["lat"]), float(c["lon"]))) for c in placed)
    return nm_between(here, (float(site["lat"]), float(site["lon"])))


def passage_open(site: dict) -> bool:
    """False once a passage's closed_utc has gone by.

    A passage has no dates because she has no appointment with it - but she does go
    through it, and once she is out the far side there is nothing left to watch. On 13
    November she came down the Guadalquivir and out over the bar at Sanlúcar at 10:56
    UTC; with a nine-mile capture reach the job would have gone on photographing an
    empty river mouth for another three quarters of an hour. Christer closes a passage
    by hand when she is through it, and the page and the job both stop at once.
    """
    closed = site.get("closed_utc")
    if not closed:
        return True
    try:
        return now_utc() < parse_iso(closed)
    except Exception:
        return True


def capture_port(position: dict, plan: dict, track: list | None = None) -> dict | None:
    """The port she is closing on and can be photographed at, or None.

    Andy gave permission for still frames on condition of a link and a mention, and Christer
    has the rewind subscription - but neither of them can be watching at 06:40 on a Sunday,
    which is the sort of hour a ship actually arrives. So the job watches instead.

    The rule is deliberately narrow: she has to be MOVING relative to the port at better
    than a knot - in or out - and be inside the approaches. That is her arrival and her
    departure, and nothing in between. It
    matters that it cannot mean anything else: she lay at anchor off Lerwick from 31 August
    to 6 September, a mile off a camera, and a rule based on distance alone would have taken
    a picture every five minutes for six days - some thousand frames of a ship not moving,
    on somebody else's bandwidth, for a folder nobody could then review.
    """
    lat, lon = position.get("lat"), position.get("lon")
    if lat is None or lon is None:
        return None
    # A fix old enough that we no longer know where she is cannot start a capture.
    try:
        age_min = (now_utc() - parse_iso(position["seen_utc"])).total_seconds() / 60
    except Exception:
        age_min = 0.0
    if age_min > 180:
        return None
    sog = position.get("sog_kn")
    cog = position.get("cog_deg")
    # No speed in the fix is not the same as no movement.
    #
    # The foundation's satellite feed sends bare positions. The job works speed and course
    # out from consecutive fixes, but only when they are between a few minutes and three
    # hours apart - and on 10 September, when she sailed from Lerwick, the gap was twelve
    # hours, so the first fix afterwards carried no speed and no course at all. The old
    # guard turned round and went home on exactly the morning it was built for.
    #
    # Her track answers the question anyway, and answers it better. What this rule wants is
    # not her speed through the water but how fast the distance to the port is shrinking,
    # and two positions give that directly - no transmitted speed required. Below.
    have_reported = sog is not None and cog is not None
    # Places she passes but does not call at - the Sound of Mull, a headland with a
    # lighthouse camera on it. She is through them in an hour and there is no arrival to
    # wait for, so the test is simply that she is inside their reach and moving: a ship
    # standing through a sound at eight knots is the picture, and there will not be a
    # second chance at it.
    for site in (plan.get("passages") or []):
        cams = [c for c in (site.get("cameras") or []) if c.get("hls") or c.get("img")]
        if not cams or not passage_open(site) or site.get("lat") is None:
            continue
        off = cam_off(site, (lat, lon), cams)
        speed = sog if have_reported else abs(
            closing_made_good(track, (float(site["lat"]), float(site["lon"]))) or 0)
        # How far out the JOB starts taking pictures, which is not the same question as
        # how far out the PAGE opens the camera. see_nm answers the second: the Sanlúcar
        # lens sees a mile and a half, so the page waits until 3 nm. Used for both, it
        # cost us the morning of 4 November. The decision is made once, at the start of a
        # round, from the last fix - so the round starting 06:20 UTC saw her 4.4 nm off at
        # 5.4 kn, outside 3 nm, and took nothing. She passed the lens at 0.19 nm at 06:46,
        # inside that very round, and the first frame was 06:50. A ship doing ten knots
        # covers five miles in a round; the reach has to be wider than that. capture_nm
        # says so per site, and a site without one keeps its old behaviour.
        reach = float(site.get("capture_nm") or site.get("see_nm") or CAPTURE_NM)
        if off > reach or speed < CAPTURE_LEAVING_KN:
            continue
        print(f"* she is passing {site['name']}, {off:.1f} nm off its nearest camera "
              f"at {speed:.1f} kn "
              f"- capturing from {len(cams)} camera(s)")
        return site

    for port in (plan.get("ports") or []):
        # "or img". The passages branch above has always taken both, and capture_frames
        # itself takes both - only this line asked for a live stream, so a camera that
        # serves a still and nothing else could be photographed but could never START a
        # round. Sanlúcar is exactly that camera: a Foscam posting one JPEG, no stream.
        cams = [c for c in (port.get("cameras") or []) if c.get("hls") or c.get("img")]
        if not cams:
            continue
        off = cam_off(port, (lat, lon), cams)
        if off > CAPTURE_NM:
            continue
        # Her speed projected onto the bearing to the port: positive coming in, negative
        # going out. Both are worth photographing, and the sign is the only difference.
        #
        # It used to demand a positive number, which is to say an arrival. That was right
        # for Lerwick and wrong for the thing that matters most now: she sails from there
        # on 10 September, and a departure under sail past the Bressay cameras is the one
        # picture the families will want. Leaving is exactly as photogenic as arriving and
        # the rule for "she is moving, and she is inside the approaches" is the same rule.
        #
        # The original worry stands and is still answered: a ship at anchor does not make
        # a knot in any direction, so the six days she lay off Lerwick still take no
        # pictures. Only the hours around a real arrival or a real departure do.
        #
        # The two thresholds are deliberately different. Coming in, one knot is enough: a
        # ship being warped the last few hundred metres onto a quay is worth a picture.
        # Going out, one knot is not evidence of anything - she lay six days off Lerwick
        # and a spring tide swings a ship on her cable at better than a knot, which would
        # have started a capture round every hour for a week. A square rigger standing out
        # of the sound is making three or four before she is clear of the pier, so the
        # outbound test asks for two and a half and loses nothing real.
        if have_reported:
            brg = bearing((lat, lon), (port["lat"], port["lon"]))
            closing = sog * math.cos(math.radians((brg - cog + 540) % 360 - 180))
        else:
            closing = closing_made_good(track, (float(port["lat"]), float(port["lon"])))
            if closing is None:
                continue
        if not (closing >= CAPTURE_CLOSING_KN or closing <= -CAPTURE_LEAVING_KN):
            continue
        way = "closing at" if closing > 0 else "standing out at"
        print(f"* she is {off:.1f} nm from the nearest camera at {port['name']},"
              f" {way} {abs(closing):.1f} kn"
              f"{'' if have_reported else ' (worked out from her track)'}"
              f" - capturing from {len(cams)} camera(s)")
        return port
    return None


# Some cameras publish each still at a dated path and offer no "current" alias. Skaping,
# who carry Port Vauban in St. Malo, are one: a new picture every quarter of an hour at
# .../port-vauban/video/2026/09/26/08-15.jpg, and their own page asks an API for the newest
# timestamp before it builds that URL.
#
# The offset is not guessable and should not be guessed. On 22 September their newest frame
# was stamped 11-30 while UTC read 10:31 and Paris read 12:31 - neither. But whatever it is,
# it is a CLOCK offset: a whole number of hours, give or take. So the job tries its own
# clock first, then an hour either side, then two, out to the far side of the world - and
# within each, the last few buckets, because the newest picture may not be uploaded yet.
#
# The offset it lands on is remembered for the rest of the run, so a camera costs one scan
# and then one request per picture. That matters when the server is somebody else's.
STILL_BACK_STEPS = 6                     # buckets to walk back within an offset
STILL_MIN_BYTES = 8000                   # smaller than this is an error page, not a photo
_STILL_SKEW: dict[str, int] = {}
# A camera that is simply down would otherwise be re-scanned - a hundred-odd requests -
# on every turn of the capture loop, which is the one time being rude would be pointless.
_STILL_DEAD: set[str] = set()


def still_offsets() -> list[int]:
    """Clock offsets to try, in minutes: ours first, then outwards an hour at a time."""
    out = [0]
    for h in range(1, 14):
        out += [h * 60, -h * 60]
    return out


def still_at(template: str, when: datetime, every_s: int = 900) -> str:
    """The URL for the bucket `when` falls in. strftime, floored to the interval."""
    step = max(1, int(every_s or 900) // 60)
    t = when.replace(second=0, microsecond=0)
    return t.replace(minute=(t.minute // step) * step).strftime(template)


def resolve_still(template: str, every_s: int = 900) -> tuple[str, bytes] | None:
    """Newest existing frame at a dated-path camera, as (url, jpeg), or None.

    It fetches rather than probes with HEAD. The first version used HEAD, because asking
    for a hundred headers is politer than asking for a hundred pictures - and that was an
    assumption about somebody else's server that I could not test from here and shipped
    anyway. When she came into St. Malo on 25 September the rule fired on eight fixes and
    not one frame was saved. A GET is the request we actually want answered, every object
    store serves it, and the body it returns IS the picture, so the hit costs one request
    instead of two and nothing is wasted.

    The scan is still bounded and still remembered, so the hundred-request case only
    happens once, and only when a camera is genuinely not there.
    """
    if template in _STILL_DEAD:
        return None
    step = max(1, int(every_s or 900) // 60)
    base = now_utc()
    known = _STILL_SKEW.get(template)
    offsets = ([known] if known is not None else []) + still_offsets()
    tried, seen = set(), {}
    for skew in offsets:
        for back in range(STILL_BACK_STEPS):
            url = still_at(template, base + timedelta(minutes=skew - back * step), every_s)
            if url in tried:
                continue
            tried.add(url)
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    body = r.read()
                if len(body) >= STILL_MIN_BYTES:
                    _STILL_SKEW[template] = skew
                    return url, body
                seen[f"{len(body)} B"] = seen.get(f"{len(body)} B", 0) + 1
            except urllib.error.HTTPError as exc:
                seen[f"HTTP {exc.code}"] = seen.get(f"HTTP {exc.code}", 0) + 1
            except Exception as exc:
                k = type(exc).__name__
                seen[k] = seen.get(k, 0) + 1
    _STILL_DEAD.add(template)
    # What came back, not just that nothing did. The old message said "nothing answered"
    # and left us with no way to tell a wrong path from a refused method from a dead host.
    what = ", ".join(f"{k} x{v}" for k, v in sorted(seen.items(), key=lambda kv: -kv[1])[:4])
    print(f"  ! no frame at {template} in {len(tried)} tries ({what or 'no replies'})"
          " - not asking again this run")
    return None


def crop_to_band(path: Path, band) -> bool:
    """Cut a frame down to the strip of it that has water in it.

    The camera at Bajo de Guia is mounted at the sailing club and most of what it sees is
    the club: lawn, hedge, paving, boats on their trailers. The water is a band across the
    top, perhaps a quarter of the height, and that band is the entire reason we have the
    picture. She crosses it turning in from the sea, and at a mile and a half she is sixty
    pixels long in a frame of two and a half thousand. Shown whole on a phone she is a
    speck in a photograph of a garden.

    So a camera may declare the strip worth keeping, as four fractions of its own frame.
    The crop starts at the very top on purpose where it can: the club prints the date and
    time into the top corner, and a frame that cannot say when it was taken is worth much
    less than one that can.

    Declining is always safe. No band, no Pillow, a band that does not make sense, a file
    that will not open - the frame is left exactly as it arrived. A smaller picture is a
    convenience; a missing one is a gap in the record.
    """
    try:
        from PIL import Image
    except Exception:
        return False
    try:
        left, top, right, bottom = (float(v) for v in band)
    except (TypeError, ValueError):
        print(f"  ! {path.name}: the camera's band is not four numbers - frame left whole")
        return False
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        print(f"  ! {path.name}: band {band} is not four fractions in order"
              f" - frame left whole")
        return False
    try:
        with Image.open(path) as raw:
            im = raw.convert("RGB")
            box = (round(left * im.width), round(top * im.height),
                   round(right * im.width), round(bottom * im.height))
            if box[2] - box[0] < 320 or box[3] - box[1] < 120:
                print(f"  ! {path.name}: that band leaves {box[2]-box[0]}x{box[3]-box[1]}"
                      f" pixels - too little to see a ship in; frame left whole")
                return False
            was = f"{im.width}x{im.height}"
            im.crop(box).save(path, "JPEG", quality=85, optimize=True, progressive=True)
    except Exception as exc:
        print(f"  ! could not crop {path.name}: {exc}")
        return False
    print(f"  cropped {path.name} from {was} to the water band"
          f" ({box[2]-box[0]}x{box[3]-box[1]})")
    return True


def grab_still(url: str, dest: Path) -> bool:
    """A camera that publishes one JPEG rather than a stream. Just fetch the JPEG.

    Salen Pier looks straight down the Sound of Mull and is the only camera on that water
    we are allowed to use; it replaces its picture about once a minute. ffmpeg has nothing
    to do here - the frame is already a frame - and refusing to save it because it did not
    arrive over HLS would have meant no picture of her in the sound at all.

    A url with a % in it is a dated path - see resolve_still - which has already fetched
    the picture while finding it, so it is written straight out rather than asked for twice.
    """
    if "%" in url:
        found = resolve_still(url)
        if not found:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(found[1])
        return True
    try:
        req = urllib.request.Request(
            url + ("&" if "?" in url else "?") + f"t={int(time.time())}",
            headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read()
    except Exception as exc:
        print(f"  ! {dest.name}: {exc}")
        return False
    if len(body) < STILL_MIN_BYTES:
        print(f"  ! {dest.name}: only {len(body)} bytes back - not a picture")
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(body)
    return True


def grab_frame(url: str, dest: Path) -> bool:
    """One frame off a live HLS stream, via ffmpeg. Isolated so a test can replace it."""
    if not shutil.which("ffmpeg"):
        print("  ! no ffmpeg on this runner - cannot capture frames")
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        out = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-nostdin",
             "-user_agent", USER_AGENT,
             "-i", url, "-frames:v", "1", "-q:v", "3", str(dest)],
            capture_output=True, text=True, timeout=40)
    except Exception as exc:
        print(f"  ! {dest.name}: {exc}")
        return False
    if out.returncode != 0 or not dest.exists() or dest.stat().st_size < 8000:
        if dest.exists():
            dest.unlink()
        print(f"  ! {dest.name}: ffmpeg gave nothing back ({(out.stderr or '').strip()[:120]})")
        return False
    return True


def capture_frames(seconds: int) -> None:
    """Grab a frame from every streamable camera, every few minutes, while she comes in.

    Runs in a thread beside the AIS listeners, so it costs the job no extra time. Frames
    land in images/shore/pending, which the album does NOT read: Christer looks at them
    first. Nothing reaches the page - seventy-two families - until a person has
    seen it. Publishing is a rename, and the file is already named for it.
    """
    plan = read_json(DATA / "ports.json", {}) or {}
    where = read_json(LATEST, {}).get("position") or {}
    # Her track as well as her latest fix: when the fix carries no speed, the track still
    # says whether the distance to the port is shrinking, which is the real question.
    track = (read_json(TRACK, {}) or {}).get("points") or []
    port = capture_port(where, plan, track)
    if not port:
        return

    # Not every camera at once. Andy has given us six streams into Lerwick and pointing
    # all six at the same minute is both a waste of his bandwidth and a folder Christer
    # cannot get through: at a frame a minute it was heading for two hundred an hour.
    #
    # Each camera already says what it is good for. Out in the approaches the ones that
    # watch the entrance are the only ones that can see her; alongside it is the ones that
    # look at the quay. A departure uses both, in that order, without being told to.
    off = nm_between((float(where["lat"]), float(where["lon"])),
                     (float(port["lat"]), float(port["lon"])))
    want = "alongside" if off <= CAPTURE_ALONGSIDE_NM else "approach"
    cams = [c for c in (port.get("cameras") or []) if c.get("hls") or c.get("img")]
    picked = [c for c in cams if c.get("best") == want] or cams
    print(f"  {len(picked)} of {len(cams)} camera(s) at {port['name']} are the "
          f"{want} ones at {off:.1f} nm")
    cams = picked
    tz = port.get("tz")
    taken, deadline = 0, now_utc() + timedelta(seconds=max(0, seconds - 30))
    while now_utc() < deadline and taken < CAPTURE_MAX_ROUND:
        held = len([p for p in PENDING_DIR.glob("*.jpg")]) if PENDING_DIR.is_dir() else 0
        if held >= PENDING_MAX:
            print(f"  ! {held} frames already waiting to be looked at - stopping there")
            return
        # Bucketed to the capture interval rather than to the minute. The file name IS
        # the deduplication - a frame whose name already exists is skipped - so the
        # bucket is what actually sets the spacing, and rounding to the minute quietly
        # made it one frame per camera per minute. CAPTURE_EVERY_S was written down,
        # documented as five minutes, and never used by anything.
        stamp = now_utc().replace(second=0, microsecond=0)
        if tz:
            # The album's convention is the clock on the shore, because that is the clock
            # printed in the corner of the frame - so the file is named in it, and a frame
            # published later needs no editing at all.
            try:
                from zoneinfo import ZoneInfo
                stamp = stamp.astimezone(ZoneInfo(tz))
            except Exception:
                pass
        for cam in cams:
            slug_name = ascii_slug(cam.get("short") or cam["name"])
            # Each camera is bucketed to its OWN interval, not to one figure for all of
            # them. A stream can give a frame whenever we ask; Skaping replaces the Port
            # Vauban picture once a quarter of an hour, and bucketing that to five minutes
            # would have saved the same photograph three times over under three names, for
            # somebody to sit and click through.
            every_min = max(1, int(cam.get("img_every_s") or CAPTURE_EVERY_S) // 60)
            at = stamp.replace(minute=(stamp.minute // every_min) * every_min)
            dest = PENDING_DIR / f"{at.strftime('%Y-%m-%d-%H%M')}-{slug_name}.jpg"
            if dest.exists():
                continue
            got = (grab_frame(cam["hls"], dest) if cam.get("hls")
                   else grab_still(cam["img"], dest))
            if got:
                if cam.get("band"):
                    crop_to_band(dest, cam["band"])
                taken += 1
                print(f"  captured {dest.name} ({dest.stat().st_size // 1024} kB)")
    if taken:
        print(f"* captured {taken} frame(s) into {PENDING_DIR.relative_to(ROOT)}")


LATEST_DIR = SHORE_DIR / "latest"


def capture_latest() -> str | None:
    """One frame from every camera at the port she is at, overwriting the last set.

    Not an album and not a candidate for one: three files that always hold the newest look
    at each camera, so the question "which of these can actually see her right now" can be
    answered by looking at three pictures instead of opening three video players. Fog moves,
    Andy swings the cameras about, and which view is worth being the default changes through
    the day - on 31 August the long view across the sound went to fog while the sea-level
    camera still had her.

    Overwritten every round on purpose. She lies at anchor for days; a growing folder would
    be hundreds of frames of the same ship not moving. Three files, always current.
    """
    # It reports why it produced nothing, because on 6 September it had produced nothing
    # for two days and the only way to find that out was to fetch the published files and
    # notice they were 404. A capture that fails quietly is a capture nobody fixes.
    # ffmpeg is needed for a stream and not for a still, so the check moved down to where
    # a stream is actually about to be grabbed. St. Malo's camera is a JPEG on a dated
    # path: refusing the whole port for want of ffmpeg would have skipped it entirely.
    plan = read_json(DATA / "ports.json", {}) or {}
    pos = read_json(LATEST, {}).get("position") or {}
    lat, lon = pos.get("lat"), pos.get("lon")
    if lat is None or lon is None:
        return "no position yet"
    for port in (plan.get("ports") or []):
        cams = [c for c in (port.get("cameras") or []) if c.get("hls") or c.get("img")]
        if not cams:
            continue
        off = nm_between((lat, lon), (port["lat"], port["lon"]))
        if off > CAPTURE_NM:
            continue
        if any(c.get("hls") for c in cams) and not shutil.which("ffmpeg"):
            return ("no ffmpeg on the runner - .github/workflows/update.yml needs the "
                    "install step, and it must also stage images/ or nothing captured "
                    "is ever pushed")
        got, failed = 0, []
        for cam in cams:
            dest = LATEST_DIR / f"{ascii_slug(cam.get('short') or cam['name'])}.jpg"
            tmp = dest.with_suffix(".tmp.jpg")
            if (grab_frame(cam["hls"], tmp) if cam.get("hls")
                    else grab_still(cam["img"], tmp)):
                tmp.replace(dest)
                got += 1
            else:
                failed.append(cam.get("short") or cam["name"])
                if tmp.exists():
                    tmp.unlink()
        print(f"* standing look at {port['name']}: {got} of {len(cams)} camera(s)")
        if failed:
            return f"{got} of {len(cams)} cameras answered; no frame from {', '.join(failed)}"
        return None
    return (f"she is not within {CAPTURE_NM:.0f} nm of a port with streams "
            "- nothing to look at")


def build_pending(live_note: str | None = None) -> None:
    """Index the frames waiting to be looked at, so ?review can show them on a phone."""
    frames = []
    if PENDING_DIR.is_dir():
        for path in sorted(PENDING_DIR.iterdir()):
            if path.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                continue
            frames.append({"file": f"images/shore/pending/{path.name}",
                           "kb": path.stat().st_size // 1024})
    frames.sort(key=lambda f: f["file"], reverse=True)
    live = []
    if LATEST_DIR.is_dir():
        for path in sorted(LATEST_DIR.iterdir()):
            if path.suffix.lower() != ".jpg":
                continue
            live.append({"file": f"images/shore/latest/{path.name}",
                         "camera": path.stem,
                         "kb": path.stat().st_size // 1024,
                         "t": iso(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc))})
    payload = {
        "live": live,
        # Why the row above is empty, when it is. Shown under ?review so the answer to
        # "why can you not see the cameras" is on the page instead of in a job log nobody
        # can reach.
        "live_note": (live_note or None) if not live else None,
        "note": ("Frames the job took by itself while she was coming in. NOTHING here is on "
                 "the page. To publish one, rename it in GitHub from "
                 "images/shore/pending/NAME to images/shore/NAME - it is already named for "
                 "the album. Delete the rest."),
        "frames": frames,
    }
    if read_json(PENDING, None) != payload:
        write_json(PENDING, payload)
        print(f"* wrote {PENDING.name} ({len(frames)} awaiting review)")


def git_added(path: Path) -> str | None:
    """When this file first appeared in the repository, as an ISO instant in UTC.

    Used for pictures whose filename says nothing - the snapshot button on a webcam player
    calls everything "Snapshot (1).png". The commit date is not when the shutter went, but
    it is within an hour or two of it and it is a fact rather than a guess. Git is the only
    place to ask: a checkout does not preserve modification times, so the mtime in a CI
    runner is the moment the runner cloned the repo, which is the same for every file.
    """
    try:
        out = subprocess.run(
            ["git", "log", "--diff-filter=A", "--format=%cI", "-1", "--", str(path)],
            cwd=str(ROOT), capture_output=True, text=True, timeout=20)
        line = (out.stdout or "").strip().splitlines()
        if line:
            when = datetime.fromisoformat(line[0])
            return iso(when.astimezone(timezone.utc))
    except Exception as exc:
        print(f"  ! could not read the commit date for {path.name}: {exc}")
    return None


def images_are_committed() -> bool:
    """Does the workflow actually push what this job writes into images/?

    A real hazard, not a theoretical one. Shrinking a 2 MB PNG means writing a new .jpg and
    deleting the PNG, and shore.json then points at the .jpg. If the commit step still
    stages only data/, the album gets published pointing at ten files that were never
    pushed - ten broken pictures on a page seventy-two families read, and the
    originals still sitting there at 2 MB each.

    So the job reads its own workflow and checks. If images/ is not staged it leaves every
    file exactly as it found it and says so, loudly, in the log. A big picture is a
    nuisance; a broken one is the page telling people something that is not true.
    """
    wf = ROOT / ".github" / "workflows" / "update.yml"
    try:
        text = wf.read_text(encoding="utf-8")
    except OSError:
        return True                    # not our workflow to reason about; assume it is fine
    return bool(re.search(r"git add[^\n]*images/", text))


def port_for_date(plan: dict, stamp: str) -> str | None:
    """Which port she was at on the day this frame was taken.

    For a frame whose filename names no camera - "Snapshot (1).png", which is what the
    rewind player calls everything - this is the only way to file it. It asks the plan, and
    it has to ask about both kinds of stay: the berth (arrive to depart) and the anchorage
    (the lying_off window). Her Lerwick frames from 31 August fall in neither the North Sea
    crossing nor the 6-10 September berth; they fall in the week she spent swinging at
    anchor off the town, and only lying_off knows about that.
    """
    day = (stamp or "")[:10]
    if len(day) != 10:
        return None
    for port in (plan.get("ports") or []):
        if not (port.get("cameras") or []):
            continue
        windows = []
        if port.get("arrive") and port.get("depart"):
            windows.append((port["arrive"], port["depart"]))
        lo = port.get("lying_off") or {}
        if lo.get("from") and lo.get("until"):
            windows.append((lo["from"][:10], lo["until"]))
        for a, b in windows:
            if a <= day <= b:
                return port["name"]
    return None


def build_shore() -> None:
    """Turn whatever is in images/shore into data/shore.json.

    The point of this is that Christer can drop a frame into the folder and be done. He
    pays Shetland Webcams for the rewind, which means he can go back and catch her at the
    right moment - and the moments worth catching happen while he is watching a camera, not
    while he is editing a JSON file. A webcam holds a day at most; a picture nobody saves in
    the next few hours is simply gone.

    GitHub Pages will not list a directory, so the page cannot discover the files by itself
    and something has to write the index. That something is this job, which already runs
    every half hour.

    The filename carries the facts:

        2026-08-31-1626-kirkabister.jpg
        ^^^^^^^^^^ ^^^^ ^^^^^^^^^^^
        date       local time (the clock in the corner of the frame), camera

    The camera part is matched against the cameras in ports.json, which is where the link
    and the owner's name already live - so the credit cannot drift out of step with the
    plan, and a frame from a camera we have not listed still gets published, just without a
    link. Captions already in shore.json are kept, so a caption can be added by hand later
    and will survive every later round.
    """
    if not SHORE_DIR.is_dir():
        return
    plan = read_json(DATA / "ports.json", {}) or {}
    cams = []
    # Passages as well as ports: a frame of her in the Sound of Mull comes off somebody's
    # camera exactly as a frame of her in Lerwick does, and it needs the same link and the
    # same credit. Ports first, so a name that somehow exists in both is read as the call.
    for site in list(plan.get("ports") or []) + list(plan.get("passages") or []):
        for cam in (site.get("cameras") or []):
            cams.append((site, cam))

    slug = ascii_slug
    port_ids = {id(q) for q in (plan.get("ports") or [])}

    old = {f.get("file"): f for f in ((read_json(SHORE, {}) or {}).get("frames") or [])}
    frames, warned = [], []
    commit_images = images_are_committed()
    # A folder per port, because a voyage with nineteen of them in one flat directory is not
    # a picture library, it is a heap. images/shore/Lerwick, images/shore/Dublin, and so on.
    # Loose files at the top level still work - that is where the first one lived - and are
    # filed under whichever port the camera in their name belongs to.
    # Read the whole tree BEFORE moving anything, and return a list rather than a
    # generator. The loop below files loose frames into their port's folder as it goes, and
    # a generator reading the directory while that happens is the oldest bug in the book:
    # "Lerwick" sorts before "snapshot (1).png", so a file moved into the Lerwick folder
    # after the walk had already passed that folder was never seen, and the album came out
    # one frame short - for one round, which is the round somebody looks.
    def walk():
        out = []
        for entry in sorted(SHORE_DIR.iterdir()):
            if entry.is_dir():
                if entry.name in ("pending", "latest"):
                    continue           # the job's own workspace, never the album
                out.extend((f, entry.name) for f in sorted(entry.iterdir()))
            else:
                out.append((entry, None))
        return out
    if not commit_images:
        warned.append("the workflow does not stage images/, so nothing in there is being "
                      "shrunk or renamed - update .github/workflows/update.yml")
    for path, folder in walk():
        if path.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
            continue
        # Keep the name it arrived under. The shrunk file is brand new, so git has never
        # heard of it, and asking git when it appeared would come back empty - leaving a
            # frame with no date for one round, which is exactly the round somebody looks.
        dropped_as = path
        if commit_images:
            path = shrink_frame(path)
        rel = ("images/shore/" + (f"{folder}/" if folder else "") + path.name)
        kb = path.stat().st_size // 1024
        if kb > SHORE_MAX_KB:
            warned.append(f"{path.name} is {kb} kB and could not be shrunk here - "
                          "worth re-exporting it smaller")
        parts = path.stem.split("-")
        stamp, tail, added = None, path.stem, False
        # YYYY-MM-DD-HHMM-name, and YYYY-MM-DD-name for a frame with no time in it
        if len(parts) >= 4 and len(parts[0]) == 4 and parts[0].isdigit():
            date = "-".join(parts[:3])
            if len(parts[3]) == 4 and parts[3].isdigit():
                stamp, tail = f"{date}T{parts[3][:2]}:{parts[3][2:]}:00", "-".join(parts[4:])
            else:
                stamp, tail = f"{date}T12:00:00", "-".join(parts[3:])
        # The rewind player names its snapshots "Snapshot (1).png", and renaming every one
        # by hand defeats the whole point of a drop-in folder. So an unparseable name is not
        # an error: the time it was committed is close enough to when it was taken, and it
        # is marked as an "added" date so the page never presents it as a capture time. The
        # picture itself carries the real one - these frames have the camera name and the
        # clock burned into the corner, which is better evidence than anything we could put
        # in a caption.
        named = stamp is not None
        if stamp is None:
            when = git_added(path) or (git_added(dropped_as) if dropped_as != path else None)
            # Last resort. In a CI runner every mtime is the moment the repo was cloned, so
            # this is nearly worthless for a file that came with the checkout - but it is
            # right for one this job has just written, and a dated picture in roughly the
            # right place beats an undated one that sorts to the bottom of the album.
            if not when:
                try:
                    when = iso(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc))
                except Exception:
                    when = None
            if when:
                stamp, added, tail = when, True, ""
        want = slug(tail)
        found = None
        if want:
            for port, cam in cams:
                # A frame in one port's folder is never from another PORT's camera.
                # 4 December: "2026-12-04-1230-avgang-ut-av-havna" in Las Palmas was
                # credited to Kristiansand havn, because "havn" is in "havna". Passages
                # stay open: the Sevilla folder holds frames from the river mouth's camera.
                if folder and id(port) in port_ids and slug(port.get("name")) != slug(folder):
                    continue
                names = {slug(cam.get("name")), slug(cam.get("short"))}
                if want in names or any(n and (want in n or n in want) for n in names):
                    found = (port, cam)
                    break
        # Look the old entry up under both names: a file the job has just filed into a
        # port folder had a different path five minutes ago, and a caption written by hand
        # must not be lost to the tidying.
        keep = old.get(rel) or old.get(f"images/shore/{path.name}") or {}
        entry = {"file": rel}
        # Which port this frame belongs to, settled before the clock is chosen: a frame
        # filed under Lerwick is on Shetland's clock even when its own name says nothing.
        where = (folder or (found[0]["name"] if found else None)
                 or port_for_date(plan, stamp or "") or keep.get("port"))
        if stamp:
            entry["t"] = stamp
            if added:
                # A git timestamp is a real instant, in UTC, and it is when the file
                # arrived rather than when the shutter went.
                entry["added"] = True
            else:
                # The time in the filename is the clock in the corner of the frame, which
                # is the shore's own time, so it is stored with the zone it was read in
                # rather than pretended to be UTC. The folder name settles it when the
                # filename names no camera: a frame in images/shore/Lerwick is on
                # Shetland's clock whatever it is called.
                by_folder = next((q.get("tz") for q in (plan.get("ports") or [])
                                  if where and q["name"].lower() == where.lower()), None)
                entry["tz"] = ((found[0].get("tz") if found else None) or by_folder
                               or keep.get("tz") or "UTC")
                entry["local"] = True
        # A loose frame at the top level gets filed into its port's folder, by the job,
        # once. Ten snapshots uploaded in one go would otherwise mean ten renames by hand
        # in the GitHub web editor - and this job is the only thing here with write access
        # to the repository, so it is the only thing that can tidy up.
        if commit_images and folder is None and where:
            home = SHORE_DIR / where
            home.mkdir(parents=True, exist_ok=True)
            target = home / path.name
            if not target.exists():
                try:
                    path.rename(target)
                    print(f"* filed {path.name} under {where}/")
                    path, folder = target, where
                    rel = f"images/shore/{where}/{path.name}"
                except OSError as exc:
                    print(f"  ! could not file {path.name}: {exc}")
        entry["file"] = rel
        entry["port"] = where
        if not entry["port"]:
            entry.pop("port")
        if found:
            port, cam = found
            entry["camera"] = cam.get("name")
            entry["url"] = cam.get("url")
            entry["by"] = cam.get("by")
        else:
            # Only worth saying when the name was TRYING to name a camera. "Snapshot (1)"
            # was never meant to, and warning about it every half hour for the rest of the
            # voyage would train whoever reads the log to ignore it.
            if want and named:
                warned.append(f"{path.name}: no camera in the plan matches {want!r} - "
                              "published without a link")
            for k in ("camera", "url", "by"):
                if keep.get(k):
                    entry[k] = keep[k]
        if keep.get("caption"):
            entry["caption"] = keep["caption"]
        frames.append(entry)

    frames.sort(key=lambda f: f.get("t") or "", reverse=True)
    payload = {
        "note": ("Built from the files in images/shore by scripts/update.py. One folder per "
                 "port - images/shore/Lerwick, images/shore/Dublin - and any name will do; "
                 "YYYY-MM-DD-HHMM-camera.jpg also gives the time and the camera. Every "
                 "frame is somebody else's picture, kept with their permission."),
        "frames": frames,
    }
    before = read_json(SHORE, None)
    if before == payload:
        print(f"  shore album unchanged ({len(frames)} frames)")
    else:
        write_json(SHORE, payload)
        print(f"* wrote {SHORE.name} ({len(frames)} frames)")
    for w in warned:
        print(f"  ! {w}")


def _where_she_is(position: dict, points: list) -> tuple[dict, float, float]:
    """The position the page publishes, and the lat/lon every other fetch must use.

    These were two facts kept in two places, and on 1 November they disagreed by a hundred
    and sixty-six miles. The marker sat where she was at half past five that morning; the
    weather grid was built around where she had been at ten past two the morning before,
    and Christer saw it at once - his dot was outside its own square of weather.

    The cause was four lines apart. A backfill can leave the track newer than the fix this
    round happened to hear - a source replaying an old position will do it every time -
    so `position` was corrected to the newest track point. `lat` and `lon` had been taken
    from `position` before that correction, and nothing took them again. Everything
    downstream - the weather where she is, the sun and moon, both forecast grids - was
    fetched at a place she had left a day and a half earlier.

    So they are not two facts any more. The correction and the coordinates come back
    together, and a caller cannot take one without the other.
    """
    if points:
        try:
            newest_t = parse_iso(points[-1]["t"])
            if not position.get("seen_utc") or newest_t > parse_iso(position["seen_utc"]):
                position = dict(position, lat=points[-1]["lat"], lon=points[-1]["lon"],
                                sog_kn=points[-1].get("sog"), cog_deg=points[-1].get("cog"),
                                heading_deg=None, seen_utc=points[-1]["t"],
                                # Not the older fix's source and flags: they are not its own.
                                source=points[-1].get("by") or "track",
                                sog_derived=bool(points[-1].get("d")))
                print("  -> position taken from the newest track point"
                      f" ({points[-1].get('by') or 'track'}, {points[-1]['t']}); what was heard"
                      " this round is older and only fills in the track")
        except Exception:
            pass
    return position, float(position["lat"]), float(position["lon"])


# ------------------------------------------------------------ other ships near her

# For the Ships button on the page: everything else aisstream hears within about thirty
# miles of her, written to data/nearby_ships.json at the end of each round. A minute is
# enough - ships transmit every few seconds to every few minutes - and it comes AFTER the
# long listen for her, so the positions are a minute old when the round is committed,
# not half an hour.
#
# None of this may cost her own position. A missing key, a refused connection or a
# malformed message ends here, logged, and the round goes on as if it had not been tried.
# On failure the previous file is left alone; the page does not draw a ship heard more
# than two hours ago, so an old list fades out by itself.
NEARBY = DATA / "nearby_ships.json"
NEARBY_NM = float(os.environ.get("NEARBY_NM", "30"))
# Three minutes, not one. A ship at a quay sends its position only every three minutes,
# so a one-minute listen heard about a third of them: 15 ships in Las Palmas on 20
# November against some eighty on VesselFinder's map of the same harbour.
NEARBY_SECONDS = int(os.environ.get("NEARBY_SECONDS", "180"))
# ...and a ship heard on an earlier round stays in the list for this long if it is not
# heard again, at the position and with the age it was heard at. The page draws nothing
# older than two hours either, so the two limits agree.
NEARBY_KEEP_H = float(os.environ.get("NEARBY_KEEP_H", "2"))
# ...except a ship lying still, which is kept for a day. 4 December, Las Palmas: in thirty
# hours aisstream had heard 96 ships lying still within a mile of her, but only 32 of them
# in the last two - the shore stations catch a moored ship now and then, not every three
# minutes. VesselFinder showed Maltese Falcon, John Paul de Joria, Age of Union and the
# rest at their quays; we showed empty basins. A ship at a quay does not move, so a fix a
# day old is still where she is, and the page says how old it is and draws it fainter.
NEARBY_KEEP_STILL_H = float(os.environ.get("NEARBY_KEEP_STILL_H", "24"))
NEARBY_STILL_KN = 0.5
NEARBY_MESSAGES = ["PositionReport", "StandardClassBPositionReport",
                   "ExtendedClassBPositionReport", "ShipStaticData", "StaticDataReport"]


def ais_type(code) -> str | None:
    """The AIS ship-type number, in words a reader knows."""
    try:
        c = int(code)
    except (TypeError, ValueError):
        return None
    named = {30: "fishing", 31: "towing", 32: "towing", 33: "dredging", 34: "diving",
             35: "military", 36: "sailing", 37: "pleasure craft", 50: "pilot",
             51: "search and rescue", 52: "tug", 53: "port tender", 55: "law enforcement",
             58: "medical"}
    if c in named:
        return named[c]
    for lo, word in ((40, "high-speed craft"), (60, "passenger"), (70, "cargo"),
                     (80, "tanker"), (90, "other")):
        if lo <= c <= lo + 9:
            return word
    return None


def nearby_box(lat: float, lon: float, nm: float) -> list:
    """aisstream's [[lat, lon], [lat, lon]] corners for a square nm either side of her."""
    dlat = nm / 60
    dlon = nm / (60 * max(0.15, math.cos(math.radians(lat))))
    return [[round(lat - dlat, 4), round(lon - dlon, 4)],
            [round(lat + dlat, 4), round(lon + dlon, 4)]]


def fetch_nearby_ships(api_key: str, lat: float, lon: float,
                       seconds: float | None = None, connect=None,
                       heard_about: dict | None = None,
                       url: str = AISSTREAM_URL, name: str = "aisstream") -> list | None:
    """Ships aisstream hears within NEARBY_NM of (lat, lon), nearest first, not her.

    None if it could not listen at all - the caller then keeps the previous file.
    `connect` is the websocket opener; the tests hand in a fake one. `heard_about`, if
    given, is filled with every name and type heard, by MMSI - including ships whose
    position did not come in this minute - so the caller can remember them.
    """
    if connect is None:
        try:
            from websockets.sync.client import connect
        except ImportError:
            print("  ! nearby ships: the 'websockets' package is missing", file=sys.stderr)
            return None
    if seconds is None:
        # A minute, not three, in approach mode: the whole round is seven minutes then,
        # and her own position is what the reader on the quay is waiting for.
        seconds = min(NEARBY_SECONDS, LISTEN_SECONDS, 60 if APPROACH_ON else NEARBY_SECONDS)
    subscribe = {"APIKey": api_key, "BoundingBoxes": [nearby_box(lat, lon, NEARBY_NM)],
                 "FilterMessageTypes": NEARBY_MESSAGES}
    where: dict[str, dict] = {}
    about: dict[str, dict] = {}
    heard = 0
    deadline = now_utc() + timedelta(seconds=seconds)
    try:
        with ais_open(connect, url=url, name=name) as ws:
            ws.send(json.dumps(subscribe))
            while True:
                left = (deadline - now_utc()).total_seconds()
                if left <= 0:
                    break
                try:
                    raw = ws.recv(timeout=min(left, 30))
                except TimeoutError:
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("error"):
                    # A refused key or a bad subscription: an answer, but not a list of
                    # ships. Return None so the previous file stands.
                    print(f"  ! nearby ships: {name} said {msg['error']}", file=sys.stderr)
                    return None
                heard += 1
                meta = msg.get("MetaData") or {}
                mmsi = str(meta.get("MMSI") or "").strip()
                if not mmsi or mmsi == str(MMSI):
                    continue                              # not her - she is drawn already
                kind = msg.get("MessageType")
                body = (msg.get("Message") or {}).get(kind) or {}
                info = about.setdefault(mmsi, {})
                name = (meta.get("ShipName") or "").strip()
                if name:
                    info["name"] = name
                if kind == "ShipStaticData":
                    if (body.get("Name") or "").strip():
                        info["name"] = body["Name"].strip()
                    if body.get("Type") is not None:
                        info["type_code"] = body.get("Type")
                    continue
                if kind == "StaticDataReport":
                    a = body.get("ReportA") or {}
                    b = body.get("ReportB") or {}
                    if a.get("Valid") and (a.get("Name") or "").strip():
                        info["name"] = a["Name"].strip()
                    if b.get("Valid") and b.get("ShipType") is not None:
                        info["type_code"] = b.get("ShipType")
                    continue
                plat = body.get("Latitude", meta.get("latitude"))
                plon = body.get("Longitude", meta.get("longitude"))
                if plat is None or plon is None:
                    continue
                try:
                    t = iso(parse_iso(str(meta.get("time_utc") or "")))
                except Exception:
                    t = iso(now_utc())
                if mmsi in where and where[mmsi]["t"] > t:
                    continue                              # keep the newest fix
                hdg = body.get("TrueHeading")
                where[mmsi] = {"lat": round(float(plat), 5), "lon": round(float(plon), 5),
                               "cog": None if body.get("Cog") in (None, 360) else round(float(body["Cog"]), 1),
                               "sog": clean_sog(body.get("Sog")),
                               "heading": None if hdg in (None, 511) else hdg, "t": t}
    except Exception as exc:
        print(f"  ! nearby ships: could not listen to {name} ({exc})", file=sys.stderr)
        return None

    if heard_about is not None:
        heard_about.update({k: v for k, v in about.items() if v})
    ships = []
    for mmsi, w in where.items():
        d = nm_between((lat, lon), (w["lat"], w["lon"]))
        if d > NEARBY_NM:
            continue                                      # the corners of the box
        info = about.get(mmsi, {})
        ships.append({"mmsi": mmsi, "name": info.get("name") or None,
                      "type": ais_type(info.get("type_code")),
                      "type_code": info.get("type_code"), **w, "nm": round(d, 1)})
    ships.sort(key=lambda x: x["nm"])
    print(f"  -> nearby ships: {len(ships)} within {NEARBY_NM:.0f} nm "
          f"({heard} messages in {seconds:.0f} s)")
    return ships


def fetch_nearby_pelyr(key: str, lat: float, lon: float, seconds: float | None = None,
                       connect=None, heard_about: dict | None = None) -> list | None:
    """The same list as fetch_nearby_ships, from Pelyr's stream. None if it could not listen.

    Pelyr's full profile carries name and type on the position frame itself, when it
    knows them, so one subscription does for both.
    """
    if connect is None:
        try:
            from websockets.sync.client import connect
        except ImportError:
            return None
    if seconds is None:
        seconds = min(NEARBY_SECONDS, LISTEN_SECONDS, 60 if APPROACH_ON else NEARBY_SECONDS)
    (s_, w_), (n_, e_) = nearby_box(lat, lon, NEARBY_NM)
    subscribe = {"type": "subscribe", "id": "nearby", "fields": "full",
                 "bbox": [{"west": w_, "south": s_, "east": e_, "north": n_}]}
    where: dict[str, dict] = {}
    about: dict[str, dict] = {}
    heard = 0
    deadline = now_utc() + timedelta(seconds=seconds)
    try:
        with connect(PELYR_URL, open_timeout=30, ping_interval=20, ping_timeout=20,
                     user_agent_header=USER_AGENT,
                     additional_headers={"Authorization": f"Bearer {key}"}) as ws:
            ws.send(json.dumps(subscribe))
            while True:
                left = (deadline - now_utc()).total_seconds()
                if left <= 0:
                    break
                try:
                    raw = ws.recv(timeout=min(left, 30))
                except TimeoutError:
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "error" or msg.get("error"):
                    print(f"  ! nearby ships: Pelyr said {json.dumps(msg)[:160]}", file=sys.stderr)
                    return None
                d = msg.get("data")
                if not isinstance(d, dict):
                    continue
                heard += 1
                mmsi = str(d.get("mmsi") or "").strip()
                if not mmsi or mmsi == str(MMSI):
                    continue
                info = about.setdefault(mmsi, {})
                if (d.get("shipname") or "").strip():
                    info["name"] = d["shipname"].strip()
                if isinstance(d.get("shiptype"), int):
                    info["type_code"] = d["shiptype"]
                if d.get("lat") is None or d.get("lon") is None or not d.get("rx_ts"):
                    continue
                try:
                    t = iso(parse_iso(str(d["rx_ts"])))
                except Exception:
                    continue
                if mmsi in where and where[mmsi]["t"] > t:
                    continue
                hdg, cog = d.get("heading"), d.get("cog")
                where[mmsi] = {"lat": round(float(d["lat"]), 5), "lon": round(float(d["lon"]), 5),
                               "cog": None if cog in (None, 360) else round(float(cog), 1),
                               "sog": clean_sog(d.get("sog")),
                               "heading": None if hdg in (None, 511) else hdg, "t": t}
    except Exception as exc:                                        # noqa: BLE001
        print(f"  ! nearby ships: could not listen to Pelyr ({exc})", file=sys.stderr)
        return None
    if heard_about is not None:
        heard_about.update({k: v for k, v in about.items() if v})
    ships = []
    for mmsi, w in where.items():
        dist = nm_between((lat, lon), (w["lat"], w["lon"]))
        if dist > NEARBY_NM:
            continue
        info = about.get(mmsi, {})
        ships.append({"mmsi": mmsi, "name": info.get("name") or None,
                      "type": ais_type(info.get("type_code")),
                      "type_code": info.get("type_code"), **w, "nm": round(dist, 1)})
    ships.sort(key=lambda x: x["nm"])
    print(f"  -> nearby ships (Pelyr): {len(ships)} within {NEARBY_NM:.0f} nm "
          f"({heard} messages in {seconds:.0f} s)")
    return ships


def merge_nearby(lists: list[list[dict]]) -> list[dict]:
    """One list from several sources: per ship the newest fix, with any name or type."""
    best: dict[str, dict] = {}
    for ships in lists:
        for x in ships:
            have = best.get(x["mmsi"])
            if have is None:
                best[x["mmsi"]] = dict(x)
                continue
            newer, older = (x, have) if x["t"] > have["t"] else (have, x)
            row = dict(newer)
            for k in ("name", "type", "type_code"):
                if row.get(k) in (None, "") and older.get(k) not in (None, ""):
                    row[k] = older[k]
            best[x["mmsi"]] = row
    return sorted(best.values(), key=lambda x: x["nm"])


# A ship sends its position every few seconds to every few minutes, but its name and type
# only about every six minutes - so a minute's listening caught the type of one ship in
# fifteen on 20 November. What is heard is therefore remembered by MMSI, in the same file,
# and filled in on later rounds: after an hour or two in a harbour most ships have both.
# Kept for NEARBY_KNOWN_DAYS and at most NEARBY_KNOWN_MAX ships, newest first.
NEARBY_KNOWN_DAYS = 30
NEARBY_KNOWN_MAX = 600


# A photograph in the popup, not only a link to one. AIS carries none; VesselFinder keeps
# one for most ships, under an id that its map asks for by MMSI. The page cannot ask -
# VesselFinder's answer carries no CORS header - so the job asks, once per ship, and the id
# is remembered with the name and type. An empty id means "no photo": asked, and not asked
# again while the ship is remembered. A few per round, with a short timeout, so a slow or
# refusing VesselFinder costs the round seconds and never her position.
SHIP_PHOTO_URL = "https://www.vesselfinder.com/api/pub/click/{mmsi}"
SHIP_PHOTO_PER_ROUND = int(os.environ.get("SHIP_PHOTO_PER_ROUND", "25"))
SHIP_PHOTO_SECONDS = 45


def ship_photo_ids(known: dict, mmsis: list) -> int:
    """Fill known[mmsi]["pic"] for ships not yet asked about. Returns how many were asked."""
    asked, start = 0, time.monotonic()
    for mmsi in mmsis:
        if asked >= SHIP_PHOTO_PER_ROUND or time.monotonic() - start > SHIP_PHOTO_SECONDS:
            break
        k = known.setdefault(mmsi, {})
        if "pic" in k or not str(mmsi).isdigit():
            continue
        asked += 1
        try:
            status, _, body = _http(SHIP_PHOTO_URL.format(mmsi=mmsi), timeout=8)
        except Exception as exc:
            print(f"  ! ship photo: no answer for {mmsi} ({exc}) - not asking more this round",
                  file=sys.stderr)
            break
        if status == 404:
            k["pic"] = ""
            continue
        if not 200 <= status < 300:
            print(f"  ! ship photo: HTTP {status} for {mmsi} - not asking more this round",
                  file=sys.stderr)
            break
        try:
            pic = str(json.loads(body.decode("utf-8")).get("pic") or "")
        except Exception:
            pic = ""
        # The id goes into a URL on the page: letters, digits and hyphens only.
        k["pic"] = pic if re.fullmatch(r"[A-Za-z0-9-]{1,120}", pic) else ""
    return asked


# Cameras the page shows only while they answer.
#
# 6 December 2026: both Mindelo cameras come from one small server in Cape Verde, and it
# was down a week before she was due - "Du må sjekke om kamera er oppe når de kommer. Er
# det oppe kan du skru det på." A camera with a "probe" in ports.json is asked each round;
# the page hides it until the answer is yes, and shows it the round after it comes back.
CAMSTATUS = DATA / "camstatus.json"
CAM_PROBE_TIMEOUT_S = float(os.environ.get("CAM_PROBE_TIMEOUT_S", "15"))


def _probe_up(url: str) -> bool:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=CAM_PROBE_TIMEOUT_S,
                                    context=ssl.create_default_context()) as r:
            return 200 <= r.status < 400
    except Exception:
        return False


def probe_cameras(probe=_probe_up) -> dict:
    """Ask every camera that has a probe whether it is there; write only what changed."""
    plan = read_json(DATA / "ports.json", {}) or {}
    urls = sorted({c["probe"] for q in (plan.get("ports") or []) + (plan.get("passages") or [])
                   for c in (q.get("cameras") or []) if c.get("probe")})
    old = read_json(CAMSTATUS, {}) or {}
    new = {}
    for u in urls:
        up = bool(probe(u))
        was = old.get(u) or {}
        new[u] = was if was.get("up") == up else {"up": up, "since": iso(now_utc())}
        if was.get("up") != up:
            print(f"  * camera {'UP' if up else 'down'}: {u}")
    if new != old:
        write_json(CAMSTATUS, new)
    return new


def update_nearby_ships(api_key: str, lat: float, lon: float, connect=None) -> None:
    """Write data/nearby_ships.json, or leave it be. Never raises."""
    # Every stream at once, not only the first. On 14 December, at anchor off Mindelo,
    # aisstream heard no ship at all round her for days, and the Ships button drew an
    # empty sea while Pelyr and Open Waters had receivers there.
    streams = ais_streams()
    key = (api_key or os.environ.get("AISSTREAM_KEY") or "").strip()
    if not streams and key:
        streams = [{"name": "aisstream", "url": AISSTREAM_URL, "key": key,
                    "source": "aisstream.io"}]
    pelyr_key = os.environ.get("PELYR_API_KEY", "").strip()
    if not streams and not pelyr_key:
        print("  -> nearby ships: no AIS key - skipped")
        return
    try:
        import threading
        old = read_json(NEARBY, {}) or {}
        known = dict(old.get("known") or {})
        heard: dict = {}
        got: dict[str, list | None] = {}
        lock = threading.Lock()

        def listen(label, fn):
            mine: dict = {}
            try:
                out = fn(mine)
            except Exception as exc:                                # noqa: BLE001
                print(f"  ! nearby ships: {label}: {exc}", file=sys.stderr)
                out = None
            with lock:
                got[label] = out
                for m_, info in mine.items():
                    heard.setdefault(m_, {}).update(info)

        jobs = [(st["source"], (lambda st: lambda mine: fetch_nearby_ships(
                    st["key"], lat, lon, connect=connect, heard_about=mine,
                    url=st["url"], name=st["name"]))(st)) for st in streams]
        if pelyr_key:
            jobs.append(("pelyr.com", lambda mine: fetch_nearby_pelyr(
                pelyr_key, lat, lon, heard_about=mine)))
        threads = [threading.Thread(target=listen, args=job, daemon=True) for job in jobs]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=NEARBY_SECONDS + 90)
        answered = {k: v for k, v in got.items() if v is not None}
        if not answered:
            print("  -> nearby ships: keeping the previous list")
            return
        by_source = {k: len(v) for k, v in sorted(answered.items())}
        ships = merge_nearby(list(answered.values()))
        print("  -> nearby ships by source: " + ", ".join(f"{k} {v}" for k, v in by_source.items())
              + f" -> {len(ships)} ships")
        stamp = iso(now_utc())
        for mmsi, info in heard.items():
            k = dict(known.get(mmsi) or {})
            if info.get("name"):
                k["name"] = info["name"]
            if info.get("type_code") is not None:
                k["type_code"] = info["type_code"]
            k["t"] = stamp
            known[mmsi] = k
        filled = 0
        for x in ships:
            k = known.get(x["mmsi"]) or {}
            if not x.get("name") and k.get("name"):
                x["name"] = k["name"]
                filled += 1
            if x.get("type_code") is None and k.get("type_code") is not None:
                x["type_code"] = k["type_code"]
                x["type"] = ais_type(k["type_code"])
                filled += 1
            if x["mmsi"] in known:
                known[x["mmsi"]]["t"] = stamp
        # Ships heard on earlier rounds and not this one: kept, as they were, while they
        # are young enough and still inside the circle round where she is now.
        fresh = {x["mmsi"] for x in ships}
        keep_from = iso(now_utc() - timedelta(hours=NEARBY_KEEP_H))
        keep_still_from = iso(now_utc() - timedelta(hours=NEARBY_KEEP_STILL_H))
        carried = 0
        for x in old.get("ships") or []:
            try:
                still = x.get("sog") is not None and float(x["sog"]) < NEARBY_STILL_KN
                if (x["mmsi"] in fresh or str(x["mmsi"]) == str(MMSI)
                        or x.get("t", "") < (keep_still_from if still else keep_from)):
                    continue
                d = nm_between((lat, lon), (float(x["lat"]), float(x["lon"])))
            except Exception:
                continue
            if d > NEARBY_NM:
                continue
            k = known.get(x["mmsi"]) or {}
            if not x.get("name") and k.get("name"):
                x["name"] = k["name"]
            if x.get("type_code") is None and k.get("type_code") is not None:
                x["type_code"], x["type"] = k["type_code"], ais_type(k["type_code"])
            ships.append({**x, "nm": round(d, 1)})
            carried += 1
        ships.sort(key=lambda x: x["nm"])
        photos_asked = ship_photo_ids(known, [x["mmsi"] for x in ships])
        for x in ships:
            k = known.get(x["mmsi"]) or {}
            if k.get("pic"):
                x["pic"] = k["pic"]
            k.setdefault("t", stamp)
        cutoff = iso(now_utc() - timedelta(days=NEARBY_KNOWN_DAYS))
        known = dict(sorted(((m, k) for m, k in known.items() if (k.get("t") or "") >= cutoff),
                            key=lambda mk: mk[1].get("t") or "", reverse=True)[:NEARBY_KNOWN_MAX])
        write_json(NEARBY, {"generated_utc": stamp, "source": ", ".join(by_source),
                            "by_source": by_source,
                            "centre": [round(lat, 4), round(lon, 4)],
                            "radius_nm": NEARBY_NM, "ships": ships, "known": known},
                   compact=False)
        named = sum(1 for x in ships if x.get("name"))
        typed = sum(1 for x in ships if x.get("type"))
        print(f"  -> nearby ships: {len(ships)} in the list ({len(ships) - carried} heard now,"
              f" {carried} kept from earlier rounds); {named} named, {typed} typed"
              f" ({filled} filled in from earlier rounds; {len(known)} ships remembered);"
              f" {sum(1 for x in ships if x.get('pic'))} with a photo ({photos_asked} asked now)")
    except Exception as exc:
        print(f"  ! nearby ships failed: {exc}", file=sys.stderr)


# ------------------------------------------------------------------ coming in, going out

# 18 November, Las Palmas. Christer stood on the quay as she came in, and the map was
# behind her the whole way. Not because the positions were old - every one was a minute
# or four old when it was published - but because they were published every half hour:
# at 09:12 the map put her two miles south of the entrance at 6.5 knots, and it went on
# saying so until 09:42, by which time she was inside and nearly alongside. A fix heard
# at 09:21 waited twenty minutes in the job for the round to end.
#
# So near a port, while she is moving or due to sail, a round listens for APPROACH_LISTEN
# seconds instead of twenty-nine minutes, and the workflow publishes after each one: a
# new position on the page about every seven minutes, and the page itself asks every
# minute while it is on. Seven, not five: GitHub Pages builds a branch at most about ten
# times an hour before it starts dropping them. None of this costs a credit - it is how
# often we PUBLISH, not how often anybody is asked.
APPROACH_NM = float(os.environ.get("APPROACH_NM", "20"))
APPROACH_LISTEN = int(os.environ.get("APPROACH_LISTEN", "360"))
APPROACH_MOVING_KN = 1.0
APPROACH_RECENT_MIN = 45
APPROACH_ON = False


def approach_mode(previous: dict | None, track_points: list, plan_ports: list,
                  passages: list | None = None) -> dict:
    """{"on": bool, "port", "nm", "why"} - whether this round should be a short one.

    On when she is within APPROACH_NM of a port she is in, bound for or has just left (or
    of a passage with a camera on it) AND either moving - a fix in the last 45 minutes at
    a knot or more, or 0.3 nm covered in that time - or the plan has her sailing from that
    port today. Arriving is caught by "moving"; sailing needs the plan, because a ship at
    the quay on the morning she leaves is not moving until she is.
    """
    off = {"on": False}
    try:
        pts = [p for p in (track_points or []) if p.get("t") and p.get("lat") is not None]
        here = None
        if pts:
            here = (float(pts[-1]["lat"]), float(pts[-1]["lon"]))
        elif previous and (previous.get("position") or {}).get("lat") is not None:
            pp = previous["position"]
            here = (float(pp["lat"]), float(pp["lon"]))
        if not here:
            return off
        reach = list(_ports_in_reach(plan_ports or [], pts))
        reach += [q for q in (passages or []) if q.get("lat") is not None]
        best, d = None, None
        for q in reach:
            dd = nm_between(here, (float(q["lat"]), float(q["lon"])))
            if d is None or dd < d:
                best, d = q, dd
        if best is None or d > APPROACH_NM:
            return off
        since = now_utc() - timedelta(minutes=APPROACH_RECENT_MIN)
        recent = [p for p in pts if parse_iso(p["t"]) >= since]
        moving = any((p.get("sog") or 0) >= APPROACH_MOVING_KN for p in recent)
        if not moving and len(recent) >= 2:
            moving = nm_between((recent[0]["lat"], recent[0]["lon"]),
                                (recent[-1]["lat"], recent[-1]["lon"])) >= 0.3
        sailing_today = best.get("depart") == today_iso()
        if not (moving or sailing_today):
            return off
        why = (f"moving, {d:.1f} nm from {best['name']}" if moving
               else f"due to sail from {best['name']} today")
        return {"on": True, "port": best.get("name"), "nm": round(d, 1), "why": why}
    except Exception as exc:
        print(f"  ! approach mode could not be worked out ({exc}) - normal round",
              file=sys.stderr)
        return off


def round_listen_seconds(listen: int, approach: dict, budget_s: str = "") -> int:
    """How long this round listens: as configured, cut to APPROACH_LISTEN in approach
    mode, and never past what the workflow has left of its run, less four minutes for
    the rest of the round."""
    out = listen
    if approach.get("on") and out > APPROACH_LISTEN:
        out = APPROACH_LISTEN
        print(f"* approach mode: {approach.get('why')} - listening {out}s, so the page"
              f" gets her every few minutes")
    try:
        budget = int(budget_s or 0)
    except ValueError:
        budget = 0
    if budget > 0 and out > max(30, budget - 240):
        out = max(30, budget - 240)
        print(f"* {budget}s left in this run - listening {out}s")
    return out


# ------------------------------------------------------------- is this rough, for here?
#
# "Er dette farlig?" - 18 December 2026. Three metres of sea and a fresh breeze look
# alarming as numbers on a page at home, and say nothing on their own about whether that
# is an ordinary December day in the trades or something she is fighting. So the page
# compares what she has now with what is normal at THIS place at THIS time of year: ten
# years of hourly wind and waves (ERA5, through Open-Meteo's archive and marine APIs),
# for the same weeks of the year, at the nearest whole degree.
#
# A whole degree is sixty miles, a day's sailing. Climate does not change faster than
# that, so it is fetched again only when she moves into another square or the window of
# weeks has slid on: about once a day at sea, never at a quay. Asked for at her own
# position, not the middle of the square, which near a coast can be dry land.
NORMALS = DATA / "normals.json"
NORMALS_YEARS = range(2016, 2026)      # ten full years
NORMALS_HALF_DAYS = 15                 # +-15 days around today: the same month, roughly
NORMALS_STEPS = list(range(0, 101, 5))  # the percentiles kept: 0, 5, ... 100


def _quantiles(vals: list) -> list | None:
    """The values at NORMALS_STEPS percent, from sorted data; None when there is none."""
    v = sorted(x for x in vals if x is not None)
    if len(v) < 50:
        return None
    return [round(v[min(len(v) - 1, int(round(q / 100 * (len(v) - 1))))], 2)
            for q in NORMALS_STEPS]


def fetch_normals(lat: float, lon: float, force: bool = False) -> dict | None:
    """What wind and waves are normal here for these weeks of the year. Cached; see above."""
    cell = [round(lat), round(lon)]
    today = now_utc().date()
    held = read_json(NORMALS, {}) or {}
    if not force and held.get("cell") == cell and held.get("centre"):
        try:
            drift = abs((today - datetime.strptime(held["centre"], "%Y-%m-%d").date()).days)
        except ValueError:
            drift = 999
        if drift <= 3 and held.get("wind_ms") and held.get("wave_m"):
            return held
    wind, wave = [], []
    for year in NORMALS_YEARS:
        try:
            mid = today.replace(year=year)
        except ValueError:                       # 29 February
            mid = today.replace(year=year, day=28)
        a = (mid - timedelta(days=NORMALS_HALF_DAYS)).isoformat()
        b = (mid + timedelta(days=NORMALS_HALF_DAYS)).isoformat()
        air = get_json("https://archive-api.open-meteo.com/v1/archive?" + urllib.parse.urlencode({
            "latitude": round(lat, 2), "longitude": round(lon, 2), "hourly": "wind_speed_10m",
            "wind_speed_unit": "ms", "start_date": a, "end_date": b, "timezone": "UTC"}),
            timeout=40)
        sea = get_json("https://marine-api.open-meteo.com/v1/marine?" + urllib.parse.urlencode({
            "latitude": round(lat, 2), "longitude": round(lon, 2), "hourly": "wave_height",
            "start_date": a, "end_date": b, "timezone": "UTC"}), timeout=40)
        wind += ((air or {}).get("hourly") or {}).get("wind_speed_10m") or []
        wave += ((sea or {}).get("hourly") or {}).get("wave_height") or []
    qw, qv = _quantiles(wind), _quantiles(wave)
    if not qw and not qv:
        print("  ! normals: the archive gave nothing for this square - keeping what we had",
              file=sys.stderr)
        return held or None
    out = {"cell": cell, "centre": today.isoformat(), "half_days": NORMALS_HALF_DAYS,
           "years": [NORMALS_YEARS[0], NORMALS_YEARS[-1]], "steps": NORMALS_STEPS,
           "wind_ms": qw, "wave_m": qv, "hours": {"wind": len(wind), "wave": len(wave)},
           "source": "ERA5 via Open-Meteo", "fetched_utc": iso(now_utc())}
    write_json(NORMALS, out)
    print(f"  -> normals for {cell[0]}°, {cell[1]}° around {today:%d %b}: wind median"
          f" {qw[10] if qw else '-'} m/s, waves median {qv[10] if qv else '-'} m")
    return out


def main() -> int:
    global LISTEN_SECONDS, APPROACH_ON
    api_key = os.environ.get("AISSTREAM_API_KEY", "").strip()
    streams = ais_streams()
    demo = not streams

    track = read_json(TRACK, {"mmsi": MMSI, "ship": SHIP_NAME, "points": []})
    # The hand-entered positions go in FIRST, before anything asks how long ago she was
    # heard. Merged only at the end, a screenshot from five minutes ago was unknown to the
    # VesselFinder gate, which could then pay for a position older than the one we had.
    points = merge_recovered(track.get("points") or [])
    previous = read_json(LATEST, {})

    # How long this round may listen. Short near a port while she moves (approach_mode),
    # and never past what the workflow has left of its run (ROUND_BUDGET_S) - the run is
    # measured in hours now, not in a fixed count of half-hour rounds.
    plan_all = read_json(DATA / "ports.json", {}) or {}
    approach = approach_mode(
        previous, points, plan_all.get("ports") or [],
        [q for q in (plan_all.get("passages") or []) if (q.get("cameras") or [])
         and passage_open(q)])
    APPROACH_ON = bool(approach.get("on"))
    LISTEN_SECONDS = round_listen_seconds(LISTEN_SECONDS, approach,
                                          os.environ.get("ROUND_BUDGET_S", ""))

    collected: list[dict] = []
    if demo:
        print("* no AISSTREAM_API_KEY or OPENWATERS_API_KEY - running in sample mode")
        position = demo_position()
        collected = [position]
    else:
        # Two sources for the same window: BarentsWatch in a background thread,
        # aisstream on the main one. Whatever each hears goes into the same pot.
        import threading

        pot: dict[str, dict] = {}
        lock = threading.Lock()
        bw_thread = threading.Thread(
            target=collect_from_barentswatch, args=(LISTEN_SECONDS, pot, lock), daemon=True)
        bw_thread.start()

        # ...every AIS stream past the first, each in a thread of its own...
        ais_threads = [threading.Thread(target=collect_from_ais_stream,
                                        args=(st, pot, lock), daemon=True)
                       for st in streams[1:]]
        ais_threads.append(threading.Thread(target=collect_from_pelyr,
                                            args=(LISTEN_SECONDS, pot, lock), daemon=True))
        for t in ais_threads:
            t.start()

        # ...and, if she is on the run in, a third thread taking pictures of her.
        cap_thread = threading.Thread(target=capture_frames, args=(LISTEN_SECONDS,),
                                      daemon=True)
        cap_thread.start()

        plan_now = read_json(DATA / "ports.json", {}) or {}
        # ...and, while VesselFinder's last answer was empty, a fourth asking it again
        # every few minutes - free until it has something.
        vf_stop = threading.Event()
        vf_thread = None
        if VF_KEY:
            vf_thread = threading.Thread(
                target=poll_vesselfinder_while_empty,
                args=(LISTEN_SECONDS, pot, lock, plan_now.get("ports") or [], points, vf_stop),
                daemon=True)
            vf_thread.start()
        position, ais_points = fetch_position_from_aisstream(
            streams[0]["key"], on_position=live_watch(plan_now, points), stream=streams[0])
        bw_thread.join(timeout=30)
        for t in ais_threads:
            t.join(timeout=60)
        vf_stop.set()
        if vf_thread is not None:
            vf_thread.join(timeout=60)

        with lock:
            for pt in ais_points:
                pot.setdefault(pt["seen_utc"], pt)
            merged = [pot[t] for t in sorted(pot)]

        # Third source: the foundation's own page. It is a rolling window of the last
        # few days rather than a live stream, so it also repairs anything the two
        # streams missed while nobody was listening - including whole hours between runs.
        for pt in fetch_from_foundation():
            pot.setdefault(pt["seen_utc"], pt)
        merged = [pot[t] for t in sorted(pot)]

        # What is left in the account, at most once a day. Kept out of the position gate
        # on purpose: that function's sequence of calls is what stands between one credit
        # and ten, and nothing else belongs in the middle of it.
        if VF_KEY:
            told = _vf_balance(read_json(VF_STATE, {}) or {})
            if told:
                write_json(VF_STATE, dict(read_json(VF_STATE, {}) or {}, **told))

        # Fourth, and only if the three free ones have left us blind near a port.
        plan_ports = (read_json(DATA / "ports.json", {}) or {}).get("ports") or []
        for pt in fetch_from_vesselfinder(merged, plan_ports, points):
            held = pot.get(pt["seen_utc"])
            if held is None:
                pot[pt["seen_utc"]] = pt
            else:
                # The same AIS message, reported by two sources - which is not a clash but
                # a confirmation, and it happens every time the foundation's feed and the
                # paid one both hear her transmit. The free copy keeps its place; the paid
                # one hands over the fields only it carries.
                #
                # Without this the paid answer was simply dropped. On 22 October that is
                # how "at anchor" - the one field we had actually spent a credit on, and
                # the one the page needed to stop calling her alongside - never reached
                # the page at all.
                merge_paid_fields(held, pt)
        merged = [pot[t] for t in sorted(pot)]

        if not merged:
            fallback = bw_latest_position()
            if fallback:
                merged = [fallback]
        collected = merged
        if collected:
            position = collected[-1]
            by_source: dict[str, int] = {}
            for pt in collected:
                by_source[pt["source"]] = by_source.get(pt["source"], 0) + 1
            print("* combined sources: " + ", ".join(f"{k} {v}" for k, v in by_source.items())
                  + f" -> {len(collected)} positions total")
        write_source_check()

    # No fresh AIS message: keep the last known position, but refresh the weather.
    fresh_fix = position is not None
    if position is None:
        position = (previous.get("position") or {}) if previous else {}
        if not position:
            print("! no position to show yet - exiting without writing files")
            return 0

    # Where she is, for the record. The weather at that place is fetched further down,
    # AFTER the track has been merged - see _where_she_is. Reading it here was half the
    # fault: the reading came from wherever this round's newest HEARD fix was, which is
    # not always where the page then drew her.
    lat, lon = float(position["lat"]), float(position["lon"])

    if fresh_fix and collected:
        # The foundation's feed reaches days back, so a fix can belong anywhere in the
        # track, not only at the end. Merge by time instead of appending, and drop a fix
        # that lands within MIN_GAP_MIN of one we already have unless it has moved.
        import bisect

        merged_pts = []
        for pt in points:
            try:
                merged_pts.append((parse_iso(pt["t"]), pt))
            except Exception:
                continue
        merged_pts.sort(key=lambda x: x[0])
        stamps = [t for t, _ in merged_pts]

        added = 0
        for fix in collected:
            try:
                when = parse_iso(fix["seen_utc"])
            except Exception:
                continue
            lat_i, lon_i = float(fix["lat"]), float(fix["lon"])

            k = bisect.bisect_left(stamps, when)
            crowded = False
            for j in (k - 1, k):
                if 0 <= j < len(merged_pts):
                    t_j, pt_j = merged_pts[j]
                    gap = abs((when - t_j).total_seconds()) / 60
                    moved = nm_between((pt_j["lat"], pt_j["lon"]), (lat_i, lon_i))
                    if gap < 0.5 or (moved < MIN_MOVE_NM and gap < MIN_GAP_MIN):
                        crowded = True
                        break
            if crowded:
                continue

            sog_v, cog_v = fix.get("sog_kn"), fix.get("cog_deg")
            entry = {"t": iso(when), "lat": round(lat_i, 5), "lon": round(lon_i, 5),
                     "sog": None if sog_v is None else round(float(sog_v), 1),
                     "cog": None if cog_v is None else round(float(cog_v))}
            # "d" means this speed was worked out from two positions rather than reported by
            # the ship. Without it the page cannot tell the two apart, and a computed number
            # ends up presented as a measurement - which is how the log came to claim a
            # speed record the ship never transmitted. One letter, because every track point
            # carries it.
            if fix.get("sog_derived") and sog_v is not None:
                entry["d"] = 1
            # Navigational status, the four values that answer a question this page asks:
            # 8 under sail and 0 under engine, which separate a polar learned from real
            # sailing from one polluted by sail drills and motoring - and 1 at anchor and
            # 5 moored, which are the only honest way to tell a ship at her cable from a
            # ship at the quay.
            #
            # 1 and 5 were added on 22 October. The page had just told seventy-two
            # families "alongside now" while she lay at anchor 0.68 nm off Funchal, inside
            # the 0.8 nm circle it calls a berth - and VesselFinder's own page said "At
            # anchor" in the same minute, because the bridge had said so. A radius cannot
            # tell a quay from an anchorage. The bridge can.
            ns = fix.get("nav_status")
            if ns in (0, 1, 5, 8):
                entry["ns"] = ns
            merged_pts.insert(k, (when, entry))
            stamps.insert(k, when)
            added += 1

        points = [pt for _, pt in merged_pts]
        print(f"  -> added {added} of {len(collected)} collected positions to the track")
        points = thin_track(drop_spikes(points))

    points = merge_recovered(points)

    # A backfill can leave the track newer than the position we just derived; keep the
    # two in step so the marker never sits behind the end of its own line - and take the
    # coordinates from the same answer, so nothing is fetched at yesterday's place.
    position, lat, lon = _where_she_is(position, points)

    weather = fetch_weather(lat, lon)
    # If a weather service is down, keep the previous reading instead of blanking the
    # cards on the page - within limits, see settle_weather.
    weather = settle_weather(weather, previous)
    # ...and what is normal here, so the page can say whether this is rough FOR HERE.
    if not demo:
        try:
            fetch_normals(lat, lon)
        except Exception as exc:
            print(f"  ! normals failed ({type(exc).__name__}: {exc}) - carrying on",
                  file=sys.stderr)

    # ---- what the crew typed in: destination, ETA, draught
    #
    # This is AIS message 5, the voyage record a mate fills in on the bridge - and it is
    # exactly what MarineTraffic shows as "ETA". It arrives only when a receiver that
    # carries message 5 hears her, which out here is seldom, and it was being thrown away
    # in between: the position record it rides on is replaced by the next fix from any
    # other source, and the voyage data died with it.
    #
    # It does not change like a position does. She keeps the same destination for a week.
    # So it is kept beside the position rather than inside it, carried forward from the
    # last time anybody heard it, with the hour it was heard so the page can say how old
    # the claim is.
    voyage = dict((previous.get("voyage") or {}) if previous else {})
    fresh = {k: position.get(k) for k in ("destination", "eta_text", "draught_m")
             if position.get(k)}
    if fresh:
        voyage.update(fresh)
        voyage["heard_utc"] = position.get("seen_utc") or iso(now_utc())
    voyage["log"] = declared_log(voyage)

    # Older points were stored with full float precision - up to sixteen digits of noise
    # on a position an AIS receiver knows to a few metres. Round the lot on the way out.
    for q in points:
        q["lat"], q["lon"] = round(float(q["lat"]), 5), round(float(q["lon"]), 5)
        if q.get("sog") is not None:
            q["sog"] = round(float(q["sog"]), 1)
        if q.get("cog") is not None:
            q["cog"] = round(float(q["cog"]))

    holes = mark_gaps(points)
    if holes:
        print(f"  -> {holes} leg(s) inshore with more than {INSHORE_GAP_MIN:.0f} min "
              f"between fixes - the page will break the track there")

    # Steps under 0.02 nm are receiver jitter while she lies still, not distance sailed.
    distance_nm = sum(
        step for step in (
            nm_between((points[i - 1]["lat"], points[i - 1]["lon"]),
                       (points[i]["lat"], points[i]["lon"]))
            for i in range(1, len(points))
        ) if step >= 0.02
    )

    sun = fetch_sun_moon(lat, lon, points)

    refresh_grids(lat, lon)
    if not demo:
        update_nearby_ships(api_key, lat, lon)
        try:
            probe_cameras()
        except Exception as exc:
            print(f"  ! camera probe failed ({type(exc).__name__}: {exc})", file=sys.stderr)

    # Every point written from now on says whether its speed was reported by the ship or
    # worked out here. Points written before that distinction existed cannot be classified
    # after the fact - the source they came from was never stored - so the page is told the
    # moment from which the answer is trustworthy, and refuses to call anything earlier a
    # record. No record for a few days is better than the wrong one for a year.
    old = read_json(TRACK, {}) or {}
    # Stamped once, on the first run that knows about the distinction, and never moved
    # afterwards. The obvious-looking refinement - "if some points already carry the flag,
    # date it from the start of the track" - is wrong, and wrong in the worst direction:
    # on that very first run the newly merged fixes DO carry the flag while every older
    # point does not, so it dated the stamp to the beginning of the voyage and quietly let
    # the unknown numbers back in as records.
    sog_from = old.get("sog_provenance_from") or iso(now_utc())
    write_json(TRACK, {"mmsi": MMSI, "ship": SHIP_NAME,
                       "sog_provenance_from": sog_from, "points": points}, compact=True)
    shown = position_with_status(position, collected, points)
    write_json(
        LATEST,
        {
            "ship": SHIP_NAME,
            "mmsi": MMSI,
            "imo": "5334561",
            "updated_utc": iso(now_utc()),
            "fresh_fix": fresh_fix,
            "demo": demo,
            "position": shown,
            "voyage": voyage or None,
            "weather": weather,
            # The page asks every minute instead of every five while this is on.
            "approach": approach if approach.get("on") else {"on": False},
            "sun": sun or {},
            "stats": {
                "points": len(points),
                "distance_nm": round(distance_nm, 1),
                "first_point_utc": points[0]["t"] if points else None,
            },
        },
    )
    # ...and if that position is her arriving somewhere, or leaving, say so out loud.
    # After the file is written, never before: the page is the thing the message links to.
    if not demo:
        try:
            plan_all = read_json(DATA / "ports.json", {}) or {}
            tell_him_she_moved(shown, plan_all, points)
            tell_him_she_declared(voyage, plan_all, points)
            # ...and the live watcher above may already have sent it twenty minutes ago.
            # That is the point of it; this one is the backstop for everything aisstream
            # cannot hear, which at Madeira was nine days running.
        except Exception as exc:
            print(f"  ! move notice failed ({type(exc).__name__}: {exc}) - carrying on",
                  file=sys.stderr)

    # Order matters here, and each step feeds the next:
    #   wake   - where she was hour by hour, and the weather that was there
    #   polar  - folds those hours into what she can actually do at each wind angle
    #   course - the isochrone route, steering by that polar
    #   ahead  - walks along the course at her measured rate of closing on the port
    build_wake(points)
    build_polar()
    build_course(lat, lon, points, position.get("cog_deg"), position.get("sog_kn"))
    build_ahead(lat, lon, position.get("sog_kn"), points)
    if not demo:
        build_portdays()
        build_routewx(lat, lon, points)
    build_orbit(points)
    build_shore()
    build_pending(capture_latest())
    update_history(weather, points, collected)
    print(f"* wrote {LATEST.name} and {TRACK.name} ({len(points)} points, {distance_nm:.0f} nm)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
