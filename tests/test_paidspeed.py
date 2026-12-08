"""The speed VesselFinder reports is kept when the free feed has the same fix without one.

8 December 2026: the page said "- kn" for the 08:39 satellite fix, though VesselFinder had
sent 7.3 knots with it.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
os.environ.setdefault("AISSTREAM_API_KEY", "fake")
import update as U                                                   # noqa: E402

fails = []
free = {"lat": 20.7484, "lon": -23.579835, "sog_kn": None, "cog_deg": None,
        "seen_utc": "2026-12-08T08:39:49Z", "source": "foundation"}
paid = {"lat": 20.7484, "lon": -23.57983, "sog_kn": 7.3, "cog_deg": 215, "nav_status": 8,
        "seen_utc": "2026-12-08T08:39:49Z", "source": "vesselfinder"}
got = U.merge_paid_fields(dict(free), paid)
if got.get("sog_kn") != 7.3 or got.get("cog_deg") != 215:
    fails.append(f"the reported 7.3 kn / 215 deg did not reach the position: {got}")
if got.get("nav_status") != 8 or got.get("source") != "foundation":
    fails.append(f"the other fields were not handled as before: {got}")

geo = dict(free, sog_kn=6.1, cog_deg=200, sog_derived=True)
got = U.merge_paid_fields(geo, paid)
if got.get("sog_kn") != 7.3 or got.get("sog_derived"):
    fails.append(f"a reported speed should replace one worked out by geometry: {got}")

told = dict(free, sog_kn=7.5, cog_deg=214)
if U.merge_paid_fields(told, paid).get("sog_kn") != 7.5:
    fails.append("a speed the ship reported through the free feed was overwritten")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
