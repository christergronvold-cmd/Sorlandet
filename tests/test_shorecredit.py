"""A photo in one port's folder is never credited to another port's camera.

4 December 2026: "2026-12-04-1230-avgang-ut-av-havna.jpg" went into images/shore/Las Palmas
and the album credited it to Kristiansand havn, because "havn" is in "havna"; and
"fra-flyet-marinaen" was credited to Funchal marina. Christer's own photos, under
somebody else's webcam's name and link. A passage's camera still matches inside a port's
folder: the Sevilla folder holds frames from the camera at the river mouth.
"""
import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import update as U  # noqa: E402

fails = []
TMP = Path(tempfile.mkdtemp())
U.DATA = TMP
U.SHORE_DIR = TMP / "shore"
U.SHORE = TMP / "shore.json"
U.images_are_committed = lambda: False
(TMP / "ports.json").write_text(json.dumps({
    "ports": [
        {"name": "Kristiansand", "lat": 58.14, "lon": 8.0,
         "cameras": [{"name": "Kristiansand havn", "short": "havn", "url": "https://k"}]},
        {"name": "Funchal", "lat": 32.6, "lon": -16.9,
         "cameras": [{"name": "Funchal marina", "short": "marina", "url": "https://f"}]},
        {"name": "Las Palmas", "lat": 28.14, "lon": -15.42},
        {"name": "Sevilla", "lat": 37.38, "lon": -6.0},
    ],
    "passages": [
        {"name": "The mouth of the Guadalquivir", "lat": 36.78, "lon": -6.36,
         "cameras": [{"name": "Bajo de Guía", "short": "river-mouth", "url": "https://s"}]},
    ]}), encoding="utf-8")
for folder, name in (("Las Palmas", "2026-12-04-1230-avgang-ut-av-havna.jpg"),
                     ("Las Palmas", "2026-12-02-1411-fra-flyet-marinaen.jpg"),
                     ("Sevilla", "2026-11-13-1157-river-mouth.jpg"),
                     ("Funchal", "2026-10-28-1030-marina.jpg")):
    (U.SHORE_DIR / folder).mkdir(parents=True, exist_ok=True)
    (U.SHORE_DIR / folder / name).write_bytes(b"\xff\xd8\xff\xd9")

with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    U.build_shore()
got = {f["file"].split("/")[-1]: f for f in json.loads(U.SHORE.read_text())["frames"]}
for name in ("2026-12-04-1230-avgang-ut-av-havna.jpg", "2026-12-02-1411-fra-flyet-marinaen.jpg"):
    if got.get(name, {}).get("camera"):
        fails.append(f"{name} in the Las Palmas folder was credited to {got[name]['camera']!r}")
    if got.get(name, {}).get("port") != "Las Palmas":
        fails.append(f"{name} is not filed under Las Palmas: {got.get(name)}")
if got.get("2026-11-13-1157-river-mouth.jpg", {}).get("camera") != "Bajo de Guía":
    fails.append("a frame in the Sevilla folder no longer finds the river mouth's camera:"
                 f" {got.get('2026-11-13-1157-river-mouth.jpg')}")
if got.get("2026-10-28-1030-marina.jpg", {}).get("camera") != "Funchal marina":
    fails.append("a frame in a port's own folder no longer finds that port's camera:"
                 f" {got.get('2026-10-28-1030-marina.jpg')}")

if fails:
    print("FAILURES")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL CHECKS PASSED")
