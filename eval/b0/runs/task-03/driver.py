"""Task-03 driver: replace scale's body via the Glyphon spike surface only."""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function, AmbiguousTarget
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

ROOT = Path(__file__).resolve().parents[4]
TASK = ROOT / "eval" / "b0" / "tasks" / "task-03"
RUN = ROOT / "eval" / "b0" / "runs" / "task-03"

source = (TASK / "source.py").read_bytes()
calls = []

tree = parse(source)
sym = find_function(tree, "scale")
assert sym is not None, "scale not found"

new_body = '"""Return x scaled by a fixed factor."""\nreturn x * 3'

out = replace_body(source, sym, new_body, indent="    ")
result = validate(out)
ok = result.ok
calls.append(
    {
        "tool": "replace_body",
        "target": "scale",
        "new_body": new_body,
        "indent": "    ",
        "ok": ok,
    }
)

if ok:
    (RUN / "final.py").write_bytes(out)
else:
    (RUN / "final.py").write_bytes(source)
    (RUN / "note.md").write_text(
        "REFUSED: validate failed after replace_body: "
        + repr(result.errors)
        + "\n"
    )

(RUN / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")

print("validate ok:", ok)
print("errors:", result.errors)
print("final bytes:")
print((RUN / "final.py").read_bytes().decode())
