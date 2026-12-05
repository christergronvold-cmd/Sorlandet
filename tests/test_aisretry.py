"""A refused aisstream handshake is tried again, not given up on.

4-5 December 2026: about every other connection failed with "timed out while waiting for
handshake response", and each failure cost a whole round - of her own position, or of the
ships around her. The map showed one boat where VesselFinder showed thirty.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
os.environ.setdefault("AISSTREAM_API_KEY", "fake")
import update as U                                                   # noqa: E402

fails = []
U.time.sleep = lambda s: None


def flaky(n_fail, msg="timed out while waiting for handshake response"):
    calls = []

    def connect(url, **kw):
        calls.append(kw)
        if len(calls) <= n_fail:
            raise TimeoutError(msg)
        return "socket"
    return connect, calls


c, calls = flaky(2)
if U.ais_open(c) != "socket" or len(calls) != 3:
    fails.append(f"two refused handshakes then a good one should connect on the third: {len(calls)}")
c, calls = flaky(5)
try:
    U.ais_open(c)
    fails.append("three refusals in a row should be reported, not swallowed")
except TimeoutError:
    pass
if len(calls) != 3:
    fails.append(f"should give up after three tries, made {len(calls)}")
c, calls = flaky(1, "HTTP 401 invalid api key")
try:
    U.ais_open(c)
    fails.append("an error that is not a refused handshake should be raised at once")
except TimeoutError:
    pass
if len(calls) != 1:
    fails.append(f"a bad key should not be retried: {len(calls)} tries")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
