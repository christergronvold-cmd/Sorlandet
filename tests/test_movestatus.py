"""The page says what she is doing, in the words the notices use.

11 December 2026: the messages for arriving, leaving and closing on a port worked well,
and the page said none of it unless she happened to be in port by the plan's dates. The
status line reads the same data/moves.json the notices are sent from.
"""
import json
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
SRC = (ROOT / "index.html").read_text()
m = re.search(r"^function moveStatus\(.*?^}", SRC, re.S | re.M)
if not m:
    print("FAILURES:\n  - could not find moveStatus in index.html")
    sys.exit(1)

fails = []
for must, why in ((r'fetch\("data/moves.json"', "the page does not fetch data/moves.json"),
                  (r'id="status"', "the header has no status line"),
                  (r"moveStatus\(movesFile,", "render does not use moveStatus")):
    if not re.search(must, SRC):
        fails.append(why)


def check(label, got, want):
    if got != want:
        fails.append(f"{label}: got {got!r}, wanted {want!r}")


NOW = "2026-12-10T16:00:00Z"
ARRIVED = {"state": "still", "at": "Mindelo", "since": "2026-12-10T15:39:24Z",
           "told": [{"t": "2026-12-10T13:51:19Z", "kind": "coming", "port": "Mindelo"},
                    {"t": "2026-12-10T15:45:38Z", "kind": "still", "port": "Mindelo"}]}

with sync_playwright() as pw:
    b = pw.chromium.launch(args=["--no-sandbox"])
    pg = b.new_page()
    pg.set_content("<!doctype html><title>t</title>")
    pg.add_script_tag(content=m.group(0) + "\nwindow.moveStatus = moveStatus;")

    def say(moves, nav=None, bound=None, now=NOW):
        r = pg.evaluate("([m, n, b, t]) => moveStatus(m, n, b, new Date(t).getTime())",
                        [moves, nav, bound, now])
        return r and (r["text"], r["since"])

    check("arrived, no status given", say(ARRIVED, 8),
          ("In port at Mindelo", "2026-12-10T15:39:24Z"))
    check("at anchor", say(ARRIVED, 1)[0], "At anchor off Mindelo")
    check("moored", say(ARRIVED, 5)[0], "Moored in Mindelo")

    leaving = dict(ARRIVED, state="underway", since="2026-12-13T09:00:00Z")
    check("leaving", say(leaving, 0), ("Under way at Mindelo", "2026-12-13T09:00:00Z"))

    coming = {"state": "sea", "at": None, "since": "2026-12-10T13:40:00Z",
              "told": [{"t": "2026-12-10T13:51:19Z", "kind": "coming", "port": "Mindelo"}]}
    check("closing on the port", say(coming, 8, "Mindelo", "2026-12-10T14:30:00Z"),
          ("Approaching Mindelo", None))
    check("a camera site reads as a place", say(
        dict(coming, told=[{"t": "2026-12-10T13:51:19Z", "kind": "coming",
                            "port": "The mouth of the Guadalquivir"}]),
        8, None, "2026-12-10T14:00:00Z")[0], "Approaching the mouth of the Guadalquivir")
    check("an old approach is not news", say(coming, 8, "Mindelo", "2026-12-10T20:00:00Z"),
          ("At sea, bound for Mindelo", None))
    check("arrived beats approaching", say(dict(ARRIVED, told=coming["told"]), 8,
                                            None, "2026-12-10T14:30:00Z")[0],
          "In port at Mindelo")
    check("at sea, no plan", say({"state": "sea"}, 8), ("At sea", None))
    check("no file, no line", say(None), None)
    check("no state, no line", say({}), None)
    b.close()

if fails:
    print("FAILURES:")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
