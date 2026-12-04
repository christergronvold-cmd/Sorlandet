"""Every destination the bridge declares goes into the ship's log, once.

4 December 2026: she declared for Mindelo at 10:38 UTC; the job mailed one person and the
page's log still ended on 18 November.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
os.environ.setdefault("AISSTREAM_API_KEY", "fake")
import update as U                                                   # noqa: E402

fails = []
v = {"destination": "CV MIN", "heard_utc": "2026-12-04T15:05:09Z"}
log = U.declared_log(v)
if [e["said"] for e in log][-1] != "CV MIN" or len(log) != len(U.DECLARED_SEED):
    fails.append(f"the seed should already end on CV MIN and not repeat it: {log}")
v["log"] = log
v["destination"] = "CVMIN"
if len(U.declared_log(v)) != len(log):
    fails.append("the same code spelled without its space was logged as a new declaration")
v["destination"] = "BR FEN"
v["heard_utc"] = "2026-12-14T08:00:00Z"
new = U.declared_log(v)
if new[-1] != {"t": "2026-12-14T08:00:00Z", "said": "BR FEN"}:
    fails.append(f"a new destination was not logged with the time it was heard: {new[-1]}")
v["log"], v["destination"] = new, ""
if len(U.declared_log(v)) != len(new):
    fails.append("a blank destination was logged")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
