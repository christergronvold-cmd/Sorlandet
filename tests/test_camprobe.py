"""A camera that may be down is shown only while it answers.

6 December 2026: the Mindelo cameras' server was down a week before she was due - "Du må
sjekke om kamera er oppe når de kommer. Er det oppe kan du skru det på."
"""
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("AISSTREAM_API_KEY", "fake")
import update as U                                                   # noqa: E402

fails = []
U.CAMSTATUS = Path(tempfile.mkdtemp()) / "camstatus.json"
mindelo = [c for q in U.read_json(U.DATA / "ports.json", {})["ports"] if q["name"] == "Mindelo"
           for c in q["cameras"]]
probes = [c["probe"] for c in mindelo if c.get("probe")]
if len(probes) != 2:
    fails.append(f"both Mindelo cameras should be probed, found {probes}")

st = U.probe_cameras(lambda u: False)
if any(st[u]["up"] for u in probes):
    fails.append("a camera that did not answer was marked up")
first = U.CAMSTATUS.stat().st_mtime_ns
U.probe_cameras(lambda u: False)
if U.CAMSTATUS.stat().st_mtime_ns != first:
    fails.append("nothing changed and the file was written anyway - a commit every round")
st = U.probe_cameras(lambda u: True)
if not all(st[u]["up"] for u in probes):
    fails.append("a camera that answered was not marked up")

page = (ROOT / "index.html").read_text(encoding="utf-8")
if "hideDownCameras(plan, camStatus)" not in page or "data/camstatus.json" not in page:
    fails.append("the page does not read the camera status before it draws")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
