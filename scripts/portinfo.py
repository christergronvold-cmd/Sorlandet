"""Fetch a short fact card for every port in the voyage plan, from English Wikipedia.

Run by hand, not by the job: what Wikipedia says about Bridgetown does not change between
two rounds, and a page read by seventy-odd families should not send each of them to
Wikipedia on every load. So this writes data/portinfo.json once, and saves the lead photo
of each article to images/ports/, so the page stays self-contained and the readers'
browsers talk to nobody but GitHub.

    python3 scripts/portinfo.py            # every port missing from portinfo.json
    python3 scripts/portinfo.py --all      # refetch every port

Text is CC BY-SA, so the card links the article. The photo's own author and licence come
from Wikimedia Commons (extmetadata) and are shown under it; a photo whose licence cannot
be read is not used.
"""
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
IMAGES = ROOT / "images" / "ports"
UA = "SorlandetVoyageTracker/1.0 (static family tracking page; run by hand)"

# The article for each port in ports.json, where the port's name is not the title.
TITLES = {
    "St. Malo": "Saint-Malo",
    "Sevilla": "Seville",
    "Las Palmas": "Las Palmas",
    "St. Martin": "Saint Martin (island)",
    "Charleston": "Charleston, South Carolina",
    "Horta": "Horta (Azores)",
}


def get(url):
    """Politely: a pause before every request, and a longer one when told to slow down.
    The first run fetched six ports and then got 429 for the other thirteen."""
    for attempt in range(5):
        time.sleep(1.5 + attempt * 10)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 4:
                raise


def strip_tags(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


def first_sentences(text, limit=420):
    """The lead, cut at a sentence end so it fits a card on a phone."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind(".\n"))
    return (cut[:end + 1] if end > 120 else cut.rsplit(" ", 1)[0] + " …").strip()


def credit_for(thumb_url):
    """Author and licence of a Commons (or local) file, from its thumbnail URL."""
    m = re.search(r"/(?:commons|en)/thumb/[0-9a-f]/[0-9a-f]{2}/([^/]+)/", thumb_url)
    if not m:
        return None
    name = urllib.parse.unquote(m.group(1))
    for site in ("commons.wikimedia.org", "en.wikipedia.org"):
        q = urllib.parse.urlencode({"action": "query", "titles": "File:" + name,
                                    "prop": "imageinfo", "iiprop": "extmetadata|url",
                                    "format": "json"})
        pages = json.loads(get(f"https://{site}/w/api.php?{q}"))["query"]["pages"]
        info = next(iter(pages.values())).get("imageinfo")
        if not info:
            continue
        meta = info[0].get("extmetadata", {})
        lic = strip_tags(meta.get("LicenseShortName", {}).get("value"))
        if not lic:
            return None
        return {"author": strip_tags(meta.get("Artist", {}).get("value")) or "unknown",
                "license": lic,
                "file_page": info[0].get("descriptionurl")}
    return None


def fetch(port):
    title = TITLES.get(port["name"], port["name"])
    url = ("https://en.wikipedia.org/api/rest_v1/page/summary/"
           + urllib.parse.quote(title.replace(" ", "_"), safe=""))
    s = json.loads(get(url))
    if s.get("type") != "standard":
        raise RuntimeError(f"{title}: {s.get('type')}")
    out = {"title": s["title"],
           "description": s.get("description", ""),
           "extract": first_sentences(s.get("extract", "")),
           "url": s["content_urls"]["desktop"]["page"]}
    thumb = (s.get("thumbnail") or {}).get("source")
    if thumb:
        credit = credit_for(thumb)
        if credit:
            # 480 px wide: sharp on a phone, small enough for a ship's-eye card.
            big = re.sub(r"/(\d+)px-", "/480px-", thumb.split("?")[0])
            slug = re.sub(r"[^a-z0-9]+", "-", port["name"].lower()).strip("-")
            ext = ".png" if big.lower().endswith(".png") else ".jpg"
            path = IMAGES / (slug + ext)
            try:
                path.write_bytes(get(big))
            except Exception:
                path.write_bytes(get(thumb))
            out["image"] = f"images/ports/{path.name}"
            out["image_credit"] = credit
    return out


def main():
    plan = json.loads((DATA / "ports.json").read_text())
    dest = DATA / "portinfo.json"
    have = {} if "--all" in sys.argv or not dest.exists() else json.loads(dest.read_text())["ports"]
    IMAGES.mkdir(parents=True, exist_ok=True)
    for port in plan["ports"]:
        if port["name"] in have:
            continue
        try:
            have[port["name"]] = fetch(port)
            print("ok  ", port["name"], "->", have[port["name"]]["title"],
                  "(photo)" if "image" in have[port["name"]] else "(no photo)")
        except Exception as e:
            print("FAIL", port["name"], e)
    dest.write_text(json.dumps({"source": "English Wikipedia (text CC BY-SA 4.0); photos "
                                          "from Wikimedia Commons, credited per photo",
                                "ports": have}, ensure_ascii=False, indent=1) + "\n")


if __name__ == "__main__":
    main()
