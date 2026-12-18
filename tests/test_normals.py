"""What is normal here: ten years of wind and waves for these weeks, cached by square.

"Er dette farlig?" - 18 December 2026. The page compares the weather now with
data/normals.json. Here: the percentiles are right, the archive is asked once per square
and window and not every round, and an empty archive keeps what we had.
Nothing goes on the network.
"""
import contextlib
import io
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import update as U  # noqa: E402

fails = []


def check(label, got, want):
    if got != want:
        fails.append(f"{label}: got {got!r}, wanted {want!r}")


check("too little data: no percentiles", U._quantiles([1, 2, 3]), None)
q = U._quantiles(list(range(101)))
check("0..100: the percentiles are the values", q, [float(x) for x in range(0, 101, 5)])
check("None values are skipped", U._quantiles([None] * 10 + list(range(101))), q)

now = [datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)]
U.now_utc = lambda: now[0]
calls = []


def server(url, timeout=30):
    calls.append(url)
    n = 31 * 24
    if "archive-api" in url:
        return {"hourly": {"wind_speed_10m": [5 + (i % 10) for i in range(n)]}}
    return {"hourly": {"wave_height": [1 + (i % 10) / 10 for i in range(n)]}}


U.get_json = server
U.NORMALS = Path(tempfile.mkdtemp()) / "normals.json"
buf = io.StringIO()
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    out = U.fetch_normals(14.74, -25.63)
    check("ten years, two sources: twenty asks", len(calls), 20)
    qs = parse_qs(urlparse(calls[0]).query)
    check("asked at her own position, not the square's middle", qs["latitude"], ["14.74"])
    check("a month around today", (qs["start_date"], qs["end_date"]), (["2016-12-03"], ["2017-01-02"]))
    check("the square", out["cell"], [15, -26])
    check("wind median", out["wind_ms"][10], 9.0)
    check("wave median", out["wave_m"][10], 1.4)

    calls.clear()
    U.fetch_normals(14.9, -25.8)                       # same square, same day
    check("same square: not asked again", len(calls), 0)
    now[0] = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
    U.fetch_normals(14.9, -25.8)                       # three days on
    check("three days on, same square: not asked again", len(calls), 0)
    now[0] = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    U.fetch_normals(14.9, -25.8)
    check("four days on: the window has slid, asked again", len(calls), 20)
    calls.clear()
    U.fetch_normals(13.2, -26.1)                       # next square south
    check("a new square: asked again", len(calls), 20)

    calls.clear()
    U.get_json = lambda url, timeout=30: (calls.append(url), None)[1]
    kept = U.fetch_normals(10.0, -28.0)
    check("archive down: keeps what it had", kept["cell"], [13, -26])

if fails:
    print("FAILURES")
    for f in fails:
        print(" -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
