"""Task 20 driver: replace beta's body via the Glyphon spike surface only."""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function, AmbiguousTarget
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

HERE = Path(__file__).resolve().parent
TASK = HERE.parent.parent / "tasks" / "task-20"
source = (TASK / "source.py").read_bytes()

calls = []

tree = parse(source)
try:
    sym = find_function(tree, "beta")
except AmbiguousTarget as exc:
    (HERE / "final.py").write_bytes(source)
    (HERE / "note.md").write_text(f"REFUSED: ambiguous target 'beta': {exc}\n")
    (HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
    raise SystemExit("REFUSED: ambiguous")

if sym is None:
    (HERE / "final.py").write_bytes(source)
    (HERE / "note.md").write_text("REFUSED: target 'beta' absent from source.py\n")
    (HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
    raise SystemExit("REFUSED: absent")

new_body = "return x * 2"
out = replace_body(source, sym, new_body)
result = validate(out)

calls.append(
    {"tool": "replace_body", "target": "beta", "new_body": new_body,
     "indent": "    ", "ok": bool(result.ok)}
)

# I1: every byte outside beta's body must be unchanged.
start, end = sym.body.start_byte, sym.body.end_byte
assert out[:start] == source[:start], "prefix bytes changed"
assert out[end:] == source[end:], "suffix bytes changed"

if not result.ok:
    # Leave source untouched on invalid result.
    (HERE / "final.py").write_bytes(source)
    (HERE / "note.md").write_text(
        f"REFUSED: replace_body result failed validate: {result.errors}\n"
    )
    (HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
    raise SystemExit("REFUSED: invalid result")

(HERE / "final.py").write_bytes(out)
(HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
print("DONE: beta body replaced; validate ok:", result.ok)
print(out.decode("utf-8"))
