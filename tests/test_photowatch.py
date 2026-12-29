"""The photo watch tells about photos of her in port, and only those, once each.

29 December 2026: Christer wants to hear when someone posts a picture of Sørlandet at
Fernando de Noronha or Paramaribo. The script only tells; this checks what it counts as a
find, that the day the photo was taken decides (a New York photo from March went up in
December with the tag sorlandet), that a failed source does not stop the others, and that
a second run reports nothing old. Nothing goes on the network.
"""
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import photowatch as P                                               # noqa: E402

fails = []


def check(label, got, want):
    if got != want:
        fails.append(f"{label}: got {got!r}, wanted {want!r}")


NORONHA = {"name": "Fernando de Noronha", "arrive": "2026-12-29", "depart": "2027-01-02"}
PARA = {"name": "Paramaribo", "arrive": "2027-01-15", "depart": "2027-01-20"}
OLD = {"name": "Mindelo", "arrive": "2026-12-13", "depart": "2026-12-17"}

# Which ports are watched when.
check("near Noronha", [p["name"] for p in P.active_ports([OLD, NORONHA, PARA], date(2026, 12, 29))],
      ["Fernando de Noronha"])
check("day before arrival", len(P.active_ports([NORONHA], date(2026, 12, 28))), 1)
check("a week after departure", len(P.active_ports([NORONHA], date(2027, 1, 9))), 1)
check("eight days after", len(P.active_ports([NORONHA], date(2027, 1, 10))), 0)
check("at sea between", P.active_ports([NORONHA, PARA], date(2027, 1, 12)), [])

# What counts as a find.
m = lambda t, p=NORONHA: P.matches(t, p)
check("ship named with tall ship", m("Sørlandet tallship anchored") is not None, True)
check("ship named with port", m("Sorlandet chegou em Noronha"), "names the ship and the port")
check("region in Norway is not the ship", m("Sørlandet sommer strand Lillesand"), None)
check("Norwegian ship in port, unnamed", m("Veleiro norueguês ancorado em Fernando de Noronha"),
      "Norwegian sailing ship at the port")
check("ordinary beach photo", m("Praia do Sancho, Fernando de Noronha"), None)
check("Paramaribo in Dutch", m("Noorse zeilschip in Paramaribo", PARA), "Norwegian sailing ship at the port")


# A fake network: one feed per (source, tag).
def item(link, taken, published, text):
    return {"link": link, "date_taken": taken, "published": published, "title": text, "tags": "",
            "description": "", "author": 'nobody@flickr.com ("A Person")', "media": {"m": link + ".jpg"}}


FEEDS = {
    ("flickr", "sorlandet"): [
        item("https://flickr/a", "2026-12-30T10:00:00-02:00", "2026-12-30T20:00:00Z", "Sørlandet tall ship Noronha"),
        # Taken in New York in March, posted in the window: not a find.
        item("https://flickr/ny", "2026-03-02T12:00:00-05:00", "2026-12-30T09:00:00Z", "Sørlandet tallship New York"),
        # Taken in the window but before arrival minus a day: not a find.
        item("https://flickr/early", "2026-12-20T12:00:00Z", "2026-12-30T09:00:00Z", "Sørlandet tallship at sea"),
    ],
    ("flickr", "fernandodenoronha"): [
        item("https://flickr/a", "2026-12-30T10:00:00-02:00", "2026-12-30T20:00:00Z", "Sørlandet tall ship Noronha"),
        item("https://flickr/beach", "2026-12-30T10:00:00-02:00", "2026-12-30T20:00:00Z", "Sancho beach Noronha"),
    ],
    ("mastodon", "fernandodenoronha"): [
        {"uri": "https://m/1", "url": "https://m/1", "created_at": "2026-12-31T12:00:00.000Z",
         "content": "<p>Navio-escola norueguês na baía! Fernando de Noronha</p>", "account": {"acct": "x@y"},
         "tags": [], "media_attachments": [{"type": "image", "preview_url": "https://m/1.jpg", "description": None}]},
        # Same words, no picture: not a find.
        {"uri": "https://m/2", "url": "https://m/2", "created_at": "2026-12-31T12:00:00.000Z",
         "content": "<p>Navio-escola norueguês em Fernando de Noronha</p>", "account": {"acct": "x@y"},
         "tags": [], "media_attachments": []},
    ],
}
calls = []


def fake_get(url):
    calls.append(url)
    if "commons" in url:
        raise OSError("too busy")
    src = "flickr" if "flickr" in url else "mastodon"
    tag = url.split("tags=")[-1] if src == "flickr" else url.split("/tag/")[-1].split("?")[0]
    import urllib.parse
    tag = urllib.parse.unquote(tag)
    data = FEEDS.get((src, tag), [])
    return {"items": data} if src == "flickr" else data


P.get = fake_get
now = datetime(2026, 12, 31, 18, tzinfo=timezone.utc)
hits, failed = P.hunt([NORONHA], now, pause=0)
check("finds", sorted(h["url"] for h in hits), ["https://flickr/a", "https://m/1"])
check("newest first", hits[0]["url"], "https://m/1")
check("port on find", {h["port"] for h in hits}, {"Fernando de Noronha"})
check("commons failure reported", any("Commons" in f for f in failed), True)
check("both sources asked", any("mastodon.social" in c for c in calls) and any("flickr.com" in c for c in calls), True)
check("ports tags asked", any("tags=fernandodenoronha" in c for c in calls), True)

# Two runs: the second tells nothing new, and nothing is written in the repo.
tmp = Path(tempfile.mkdtemp())
P.STATE = tmp / "seen.json"
P.time.sleep = lambda s: None
P.notify = lambda n, port: notes.append((n, port))
notes = []
P.ROOT = tmp
(tmp / "data").mkdir()
import json                                                         # noqa: E402
(tmp / "data" / "ports.json").write_text(json.dumps({"ports": [NORONHA, PARA]}))


class FakeDT(datetime):
    @classmethod
    def now(cls, tz=None):
        return now


P.datetime = FakeDT
import contextlib                                                   # noqa: E402
import io                                                           # noqa: E402

out = io.StringIO()
with contextlib.redirect_stdout(out):
    P.main([])
first = out.getvalue()
check("first run lists both", first.count("NY  "), 2)
check("first run notifies", notes, [(2, "Fernando de Noronha")])
check("link printed", "https://flickr/a" in first, True)
out = io.StringIO()
with contextlib.redirect_stdout(out):
    P.main([])
check("second run quiet", "Ingen nye bilder." in out.getvalue(), True)
check("no second notification", len(notes), 1)
out = io.StringIO()
with contextlib.redirect_stdout(out):
    P.main(["--all"])
check("--all shows old ones", out.getvalue().count("https://"), 2)
check("state outside repo dir", sorted(p.name for p in tmp.iterdir()), ["data", "seen.json"])

if fails:
    print("FAILURES")
    for f in fails:
        print(" -", f)
else:
    print("ALL CHECKS PASSED")
