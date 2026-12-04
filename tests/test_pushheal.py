"""The job must get its work onto main even when a hand edit lands under it.

4 December 2026: a hand edit to data/shore.json was pushed while the job held its own
commit of the same file. Every rebase stopped on the same conflict, was aborted and was
tried again, and from 12:50 to 15:03 UTC nothing reached main - the map kept her at the
quay in Las Palmas while she sailed past La Isleta.

This takes sync() and save() out of .github/workflows/update.yml as they are and runs them
against real git repositories, with that conflict set up on purpose. It also checks that
the run watches itself, because GitHub's scheduler fired the hourly guard twice that day.
"""
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WF = (ROOT / ".github" / "workflows" / "update.yml").read_text(encoding="utf-8")
fails = []

m = re.search(r"^ {10}sync\(\) \{\n.*?^ {10}\}\n\n.*?^ {10}save\(\) \{\n.*?^ {10}\}\n", WF,
              re.S | re.M)
if not m:
    print("FAILURES\n  - could not find sync() and save() in update.yml")
    sys.exit(1)
FUNCS = "\n".join(line[10:] for line in m.group(0).splitlines())

for needle, why in (
        ("PUSH_DEAD_S", "the run no longer ends itself when nothing reaches main"),
        ("last_ok=$(date +%s)", "save() no longer records when a push got through"),
        ("STALE_MIN", "the guard no longer checks when the bot last saved"),
        ("fresh() {\n            sync", "the pull at the top of each round no longer heals")):
    if needle not in WF:
        fails.append(why)


def sh(cmd, cwd):
    r = subprocess.run(["bash", "-c", cmd], cwd=cwd, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout.strip()


# A Mac has no GNU timeout; the functions only need it to run the command.
PRELUDE = 'timeout() { shift; "$@"; }\nGIT_TIMEOUT=60\n' + FUNCS + "\n"

tmp = Path(tempfile.mkdtemp())
env_git = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main"]
subprocess.run(["git", *env_git, "init", "-q", "--bare", str(tmp / "origin.git")], check=True)
seed = tmp / "seed"
subprocess.run(["git", "clone", "-q", str(tmp / "origin.git"), str(seed)], check=True)
for d in (seed,):
    git(d, "config", "user.name", "t")
    git(d, "config", "user.email", "t@t")
(seed / "data").mkdir()
(seed / "data" / "shore.json").write_text('{"frames": ["a.jpg"]}\n')
(seed / "data" / "track.json").write_text('{"points": [1]}\n')
(seed / "images").mkdir()                     # save() stages data/ and images/
(seed / "images" / ".keep").write_text("")
git(seed, "add", ".")
git(seed, "commit", "-qm", "seed")
git(seed, "push", "-q", "origin", "HEAD:main")

job, hand = tmp / "job", tmp / "hand"
for d in (job, hand):
    subprocess.run(["git", "clone", "-q", "-b", "main", str(tmp / "origin.git"), str(d)],
                   check=True)
    git(d, "config", "user.name", "t")
    git(d, "config", "user.email", "t@t")

# Somebody renames a picture by hand and pushes...
(hand / "data" / "shore.json").write_text('{"frames": ["a-renamed.jpg"]}\n')
git(hand, "commit", "-qam", "hand edit")
git(hand, "push", "-q")

# ...while the job rebuilds the same line and has a new position to save.
(job / "data" / "shore.json").write_text('{"frames": ["a.jpg", "b.jpg"]}\n')
(job / "data" / "track.json").write_text('{"points": [1, 2]}\n')
rc, out = sh(PRELUDE + 'save "Position"', job)
git(job, "fetch", "-q")
if git(job, "rev-parse", "HEAD") != git(job, "rev-parse", "origin/main"):
    fails.append("after a conflicting hand edit the job's save did not reach main:\n"
                 + out[-600:])
main_track = git(job, "show", "origin/main:data/track.json")
if "2" not in main_track:
    fails.append("the new position was lost on the way to main - only the clashing lines"
                 " should give way, not the rest of the round")
if "a-renamed.jpg" not in git(job, "show", "origin/main:data/shore.json"):
    fails.append("the hand edit on main was overwritten by the job")
if "rebase" in git(job, "status"):
    fails.append("the job was left in the middle of a rebase")

# The state the job was actually stuck in: a local commit that cannot be replayed.
git(hand, "pull", "-q", "--rebase")
(hand / "data" / "track.json").write_text('{"points": [1, 2, "hand"]}\n')
git(hand, "commit", "-qam", "hand edit 2")
git(hand, "push", "-q")
(job / "data" / "track.json").write_text('{"points": [1, 2, "job"]}\n')
git(job, "commit", "-qam", "Position stuck")
rc, out = sh(PRELUDE + "sync", job)
if rc != 0 and "rebase" in git(job, "status"):
    fails.append("sync() left a wedged commit in the middle of a rebase")
git(job, "fetch", "-q")
if git(job, "merge-base", "HEAD", "origin/main") != git(job, "rev-parse", "origin/main"):
    fails.append("after sync() the job is still not on top of main - the next push would"
                 " stop on the same conflict again, round after round")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
