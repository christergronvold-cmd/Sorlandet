"""Open the map before the page loads, for tests that look at the map.

In port the map is folded away until a reader asks for it (applyMapFold in index.html).
The map tests serve the real data, so from 29 December 2026, with her lying at Fernando de
Noronha, they found a folded map and nothing to click. This does what the reader's button
does, for every port: the page then shows the map as it would at sea.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def script(root=ROOT):
    ports = json.loads((Path(root) / "data" / "ports.json").read_text())["ports"]
    keys = [f"mapopen:{p['name']}:{p.get('arrive')}" for p in ports]
    return f"try {{ for (const k of {json.dumps(keys)}) localStorage.setItem(k, '1'); }} catch (e) {{}}"


def open_map(page_or_context, root=ROOT):
    page_or_context.add_init_script(script(root))
