"""Bildevakt: look for photos other people post of Sørlandet in port, and tell Christer.

Only tells. Nothing goes into the app, nothing is committed, nothing is downloaded. The
pupils are minors and the photos belong to whoever took them, so a person looks at each
find and decides; at most the page links to a post, never copies it.

Runs by itself on the Mac every three hours (see load_ports), or by hand (python3 is
enough, no venv):

    python3 scripts/photowatch.py            # new finds since last run, with a Mac notification
    python3 scripts/photowatch.py --all      # everything that matches, seen or not
    python3 scripts/photowatch.py --quiet    # no notification, just the list

Sources, all open and keyless:
  - Flickr's public tag feeds (sorlandet, the port's tags);
  - Mastodon's public hashtag timeline on mastodon.social, which also carries posts from
    other servers that people there follow;
  - Wikimedia Commons, the category for the ship.
Facebook and Instagram have no open search and do not allow scripts to read them, so
they are not here; Bluesky's search wants a login since 2026.

A post counts when it names the ship and either looks like it is about a ship or names
the port she is near, or when it names the port and talks about a Norwegian sailing ship
without naming her. Only posts from the days she is near a port, from a day before arrival
until a week after departure, are looked at, by the day the photo was taken where the source
says (Flickr), otherwise the day it was posted.

What has been reported is remembered in ~/.cache/sorlandet-photowatch.json, outside the
repo, so the next run tells only what is new.
"""
import html
import json
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = Path.home() / ".cache" / "sorlandet-photowatch.json"
UA = "SorlandetVoyageTracker/1.0 (photo watch, run by hand)"
BEFORE_DAYS = 1
AFTER_DAYS = 7

# Tags and words per port, as people there write them. Ports not listed fall back to
# their name.
PORT_WORDS = {
    "Fernando de Noronha": ["fernando de noronha", "fernandodenoronha", "noronha"],
    "Paramaribo": ["paramaribo", "suriname", "surinam"],
    "Bridgetown": ["bridgetown", "barbados"],
}
PORT_TAGS = {
    "Fernando de Noronha": ["fernandodenoronha", "noronha"],
    "Paramaribo": ["paramaribo", "suriname"],
    "Bridgetown": ["bridgetown", "barbados"],
}
NAME = re.compile(r"s(ø|o|oe)rlandet", re.I)
SHIP = re.compile(r"fullrigg|full[- ]?rigged|tall ?ship|sail ?training|skoleskip|seilskute|"
                  r"veleiro|navio|barco|zeilschip|schip|tallship|sailing ship|ship\b|skip\b|"
                  r"seil|sail|mast|vessel|bateau|voilier", re.I)
NORWEGIAN = re.compile(r"norueg|noorse|norweg|norsk|norw|noruega|noorwegen|norge|norway", re.I)


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def text_of(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return html.unescape(re.sub(r"\s+", " ", s)).strip()


def active_ports(ports, today):
    out = []
    for q in ports:
        if not (q.get("arrive") and q.get("depart")):
            continue
        a, d = date.fromisoformat(q["arrive"]), date.fromisoformat(q["depart"])
        if a - timedelta(days=BEFORE_DAYS) <= today <= d + timedelta(days=AFTER_DAYS):
            out.append(q)
    return out


def words_for(port):
    return PORT_WORDS.get(port["name"], [port["name"].lower()])


def matches(text, port):
    """Which reason the post counts for this port, or None."""
    low = text.lower()
    at_port = any(w in low for w in words_for(port))
    if NAME.search(text) and (SHIP.search(text) or at_port):
        return "names the ship" + (" and the port" if at_port else "")
    if at_port and NORWEGIAN.search(text) and SHIP.search(text):
        return "Norwegian sailing ship at the port"
    return None


def flickr(tag):
    url = ("https://www.flickr.com/services/feeds/photos_public.gne?format=json&nojsoncallback=1&tags="
           + urllib.parse.quote(tag))
    for i in get(url).get("items", []):
        yield {"id": "flickr:" + i["link"], "source": "Flickr", "url": i["link"],
               "when": i.get("published") or "", "taken": i.get("date_taken") or "",
               "by": re.sub(r'^.*\("(.*)"\)$', r"\1", i.get("author", "")),
               "text": " ".join([i.get("title", ""), i.get("tags", ""), text_of(i.get("description"))]),
               "picture": i.get("media", {}).get("m")}


def mastodon(tag):
    url = "https://mastodon.social/api/v1/timelines/tag/" + urllib.parse.quote(tag) + "?limit=40"
    for s in get(url):
        media = [m for m in s.get("media_attachments", []) if m.get("type") in ("image", "video", "gifv")]
        if not media:
            continue
        yield {"id": "mastodon:" + (s.get("uri") or s["url"]), "source": "Mastodon", "url": s.get("url") or s.get("uri"),
               "when": s.get("created_at", ""), "taken": "",
               "by": (s.get("account") or {}).get("acct", ""),
               "text": " ".join([text_of(s.get("content"))] + [m.get("description") or "" for m in media]
                                + ["#" + t.get("name", "") for t in s.get("tags", [])]),
               "picture": media[0].get("preview_url")}


def commons():
    url = ("https://commons.wikimedia.org/w/api.php?action=query&list=categorymembers&format=json"
           "&cmtitle=" + urllib.parse.quote("Category:Sørlandet (ship, 1927)")
           + "&cmtype=file&cmsort=timestamp&cmdir=desc&cmlimit=30&cmprop=title|timestamp")
    for m in get(url).get("query", {}).get("categorymembers", []):
        page = "https://commons.wikimedia.org/wiki/" + urllib.parse.quote(m["title"].replace(" ", "_"))
        # Everything in this category is the ship, so its name goes in the text.
        yield {"id": "commons:" + m["title"], "source": "Wikimedia Commons", "url": page,
               "when": m.get("timestamp", ""), "taken": "", "by": "",
               "text": "Sørlandet ship " + m["title"], "picture": None}


def searches(ports):
    tags = ["sorlandet", "sørlandet", "fullriggerensorlandet"]
    for p in ports:
        tags += PORT_TAGS.get(p["name"], [p["name"].lower().replace(" ", "")])
    for t in dict.fromkeys(tags):
        yield "Flickr #" + t, (lambda t=t: flickr(t))
        yield "Mastodon #" + t, (lambda t=t: mastodon(t))
    yield "Commons", commons


def parse_when(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def hunt(ports, now, pause=1.0):
    """All matching posts, newest first, and the sources that failed."""
    found, failed = {}, []
    for label, fetch in searches(ports):
        try:
            items = list(fetch())
        except Exception as e:                                       # noqa: BLE001
            failed.append(f"{label}: {e}")
            continue
        finally:
            time.sleep(pause)
        for it in items:
            # A photo counts by the day it was taken when we know it: on 13 December a
            # picture taken in New York in March went up with the tag sorlandet.
            when = parse_when(it["taken"]) if it["taken"] else parse_when(it["when"])
            if when is None:
                continue
            for p in ports:
                start = datetime.fromisoformat(p["arrive"]).replace(tzinfo=timezone.utc) - timedelta(days=BEFORE_DAYS)
                end = datetime.fromisoformat(p["depart"]).replace(tzinfo=timezone.utc) + timedelta(days=AFTER_DAYS + 1)
                if not (start <= when < end):
                    continue
                why = matches(it["text"], p)
                if why and it["id"] not in found:
                    found[it["id"]] = dict(it, port=p["name"], why=why)
    hits = sorted(found.values(), key=lambda h: h["when"], reverse=True)
    return hits, failed


def load_state():
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {"seen": {}}


def save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=1, ensure_ascii=False))


def notify(n, port):
    if sys.platform != "darwin":
        return
    msg = f"{n} nye bilder av Sørlandet ({port}). Kjør bildevakten for lenker." if n > 1 \
        else f"Et nytt bilde av Sørlandet ({port}). Kjør bildevakten for lenken."
    subprocess.run(["osascript", "-e", f'display notification "{msg}" with title "Bildevakt" sound name "Glass"'],
                   check=False)


# The Mac runs this every three hours from ~/Library/LaunchAgents/no.sorlandet.photowatch.plist,
# from a copy in ~/Library/Application Support/SorlandetPhotowatch: macOS does not let a
# background job read ~/Documents, where the repo is. That copy reads the ports from GitHub.
PORTS_URL = "https://raw.githubusercontent.com/christergronvold-cmd/Sorlandet/main/data/ports.json"


def load_ports():
    try:
        return json.loads((ROOT / "data" / "ports.json").read_text())
    except OSError:
        return get(PORTS_URL)


def main(argv):
    show_all = "--all" in argv
    quiet = "--quiet" in argv
    now = datetime.now(timezone.utc)
    ports = active_ports(load_ports()["ports"], now.date())
    if not ports:
        print("Hun er ikke i nærheten av noen havn nå, så det er ingenting å lete etter.")
        return 0
    print("Leter etter bilder fra: " + ", ".join(p["name"] for p in ports))
    hits, failed = hunt(ports, now)
    state = load_state()
    new = [h for h in hits if h["id"] not in state["seen"]]
    shown = hits if show_all else new
    for h in shown:
        mark = "" if h["id"] in state["seen"] else "NY  "
        print(f"\n{mark}{h['when'][:16].replace('T', ' ')} UTC · {h['source']} · {h['port']} · {h['why']}")
        if h["by"]:
            print(f"    av {h['by']}" + (f", tatt {h['taken'][:10]}" if h["taken"] else ""))
        print(f"    {h['text'][:160]}")
        print(f"    {h['url']}")
    if not shown:
        print("Ingen nye bilder." if not show_all else "Ingen treff.")
    for f in failed:
        print(f"(kom ikke frem: {f})")
    for h in new:
        state["seen"][h["id"]] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    save_state(state)
    if new and not quiet:
        notify(len(new), new[0]["port"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
