""""To go" must never be shorter than the straight line to the port.

9 December 2026, on the way to Mindelo: the page said 78 nm to go. Christer worked out
68 nm from that at 7.3 knots two hours on. The port was 105 nm away as the crow flies.
The tile projected her onto the planned line and took the rest of the line from the
point abeam of her - not from where she was, well to one side of the plan.
"""
import json
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
SRC = (ROOT / "index.html").read_text()

fns = []
for name in ("nm", "alongLeg", "legToRun"):
    m = re.search(rf"^function {name}\(.*?^}}", SRC, re.S | re.M)
    if not m:
        print(f"FAILURES:\n  - could not find {name} in index.html")
        sys.exit(1)
    fns.append(m.group(0))

fails = []
if "const planRun = legToRun(" not in SRC or "return legToRun(ahead.route" not in SRC:
    fails.append("the To go tile does not use legToRun, for the plan and the expected course alike")

# The leg as planned on 9 December: Las Palmas, the waypoints, Mindelo.
LEG = [[28.1, -15.3], [28.1, -15.3], [27.8, -15.3], [17.0, -24.9], [16.9, -24.8],
       [16.885, -24.99]]
HER = [18.609065, -25.337335]                       # 09:02 UTC, 9 December

with sync_playwright() as pw:
    b = pw.chromium.launch(args=["--no-sandbox"])
    pg = b.new_page()
    pg.set_content("<!doctype html><title>t</title>")
    pg.add_script_tag(content="\n".join(fns) + "\nwindow.legToRun = legToRun; window.nm = nm;"
                      "\nwindow.alongLeg = alongLeg;")

    def ev(js):
        return pg.evaluate(js)

    crow = ev(f"() => nm({HER}, [16.885, -24.99])")
    along = ev(f"() => {{ const a = alongLeg({json.dumps(LEG)}, {HER});"
               f" return a.legLength - a.covered; }}")
    got = ev(f"() => legToRun({json.dumps(LEG)}, {HER})")
    if not 100 < crow < 110:
        fails.append(f"straight line from her to Mindelo should be about 105 nm, got {crow:.1f}")
    if not along < crow:
        fails.append(f"this case only tests anything if the plan reads short: along {along:.1f},"
                     f" straight {crow:.1f}")
    if abs(got - crow) > 0.01:
        fails.append(f"off the plan she has {crow:.0f} nm to go, the tile says {got:.0f}")

    # On the line, the planned track still counts, round its corners.
    on = [22.4, -19.38]                             # on the long leg
    a2 = ev(f"() => {{ const a = alongLeg({json.dumps(LEG)}, {on}); return a.legLength - a.covered; }}")
    g2 = ev(f"() => legToRun({json.dumps(LEG)}, {on})")
    if abs(g2 - a2) > 0.01:
        fails.append(f"on the planned line the tile should follow the line: {g2:.1f} vs {a2:.1f}")

    # At the quay: nothing to go, and never negative.
    g3 = ev("() => legToRun([[28.1, -15.3], [16.885, -24.99]], [16.885, -24.99])")
    if not 0 <= g3 < 0.01:
        fails.append(f"at the quay it should read 0, got {g3}")
    b.close()

if fails:
    print("FAILURES:")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
