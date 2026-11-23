"""Task-04 driver: replace total's body via the Glyphon spike surface only."""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function, AmbiguousTarget
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

ROOT = Path(__file__).resolve().parents[4]
TASK = ROOT / "eval" / "b0" / "tasks" / "task-04"
RUN = ROOT / "eval" / "b0" / "runs" / "task-04"

source = (TASK / "source.py").read_bytes()
calls = []

tree = parse(source)
try:
    sym = find_function(tree, "total")
except AmbiguousTarget as exc:
    sym = None
    ambiguity = str(exc)
else:
    ambiguity = None

new_body = "acc = 0\nfor i in range(n):\n    acc += i"

if sym is None:
    reason = ambiguity or "total not found in source"
    calls.append(
        {
            "tool": "replace_body",
            "target": "total",
            "new_body": new_body,
            "indent": "    ",
            "ok": False,
        }
    )
    (RUN / "final.py").write_bytes(source)
    (RUN / "note.md").write_text(f"REFUSED: {reason}\n")
else:
    out = replace_body(source, sym, new_body, indent="    ")
    result = validate(out)
    # I1: every byte outside the body must be unchanged.
    outside_preserved = (
        out[: sym.body.start_byte] == source[: sym.body.start_byte]
        and out[len(out) - (len(source) - sym.body.end_byte):]
        == source[sym.body.end_byte:]
    )
    ok = result.ok and outside_preserved
    calls.append(
        {
            "tool": "replace_body",
            "target": "total",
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
            "REFUSED: replace_body result invalid "
            f"(validate ok={result.ok}, errors={result.errors!r}, "
            f"outside_preserved={outside_preserved})\n"
        )

(RUN / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")

print("validate ok:", result.ok if sym is not None else "n/a (refused)")
if sym is not None:
    print("errors:", result.errors)
    print("outside body preserved:", outside_preserved)
print("final bytes:")
print((RUN / "final.py").read_bytes().decode())
