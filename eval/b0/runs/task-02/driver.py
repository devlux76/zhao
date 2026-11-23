"""Task 02 driver: replace greet's body via the Glyphon spike surface only."""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function, AmbiguousTarget
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

RUN = Path(__file__).resolve().parent
SRC = RUN.parents[1] / "tasks" / "task-02" / "source.py"

TARGET = "greet"
NEW_BODY = 'return "HI " + name.upper()'

source = SRC.read_bytes()
calls = []
note = None
final = source

tree = parse(source)
try:
    sym = find_function(tree, TARGET)
except AmbiguousTarget as e:
    note = f"REFUSED: ambiguous target {TARGET!r}: {e}"
    sym = None

if sym is None and note is None:
    note = f"REFUSED: target {TARGET!r} not found in source.py"

if sym is not None:
    out = replace_body(source, sym, NEW_BODY)
    result = validate(out)
    applied = result.ok
    calls.append(
        {
            "tool": "replace_body",
            "target": TARGET,
            "new_body": NEW_BODY,
            "indent": "    ",
            "ok": applied,
        }
    )
    if applied:
        # Sanity: bytes outside the body range must be untouched (I1).
        assert out[: sym.body.start_byte] == source[: sym.body.start_byte]
        tail_len = len(source) - sym.body.end_byte
        assert out[len(out) - tail_len :] == source[sym.body.end_byte :]
        final = out
    else:
        note = (
            f"REFUSED: replace_body output failed validate: "
            f"{[ (r.start_byte, r.end_byte) for r in result.errors ]}"
        )

(RUN / "final.py").write_bytes(final)
(RUN / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
if note:
    (RUN / "note.md").write_text(note + "\n")

print("final bytes:")
print(final.decode("utf-8"))
print("validate ok:", validate(final).ok)
print("note:", note)
