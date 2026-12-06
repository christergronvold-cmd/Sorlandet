"""One notice, in the app - the GitHub mail only when the app was not reached.

6 December 2026: "Den sender meg melding i appen pluss en mail fra github. Jeg trenger
ikke mailen. det holder med app."
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
os.environ.setdefault("AISSTREAM_API_KEY", "fake")
import update as U                                                   # noqa: E402

fails = []
issues = []
U.open_issue = lambda title, body: (issues.append(title) or True)

U.send_push = lambda title, line: 1
if not U.notify("t", "body", "line") or issues:
    fails.append(f"the app was reached, and a GitHub issue (= a mail) was opened anyway: {issues}")

U.send_push = lambda title, line: 0
if not U.notify("t2", "body", "line") or issues != ["t2"]:
    fails.append("the app was not reached, and no GitHub issue was opened as the fallback")

src = (Path(U.__file__)).read_text(encoding="utf-8")
outside = [ln for ln in src.splitlines()
           if "open_issue(" in ln and "def open_issue" not in ln and "return open_issue(title, body)" not in ln]
if outside:
    fails.append(f"something still opens an issue directly, past notify(): {outside}")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
