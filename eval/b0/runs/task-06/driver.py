"""Task 06: replace squares' comprehension body with an explicit loop.

All code modification goes through the Glyphon spike surface only.
"""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function, AmbiguousTarget
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

RUN = Path(__file__).resolve().parent
SOURCE = RUN.parent.parent / "tasks" / "task-06" / "source.py"

NEW_BODY = "out = []\nfor n in nums:\n    out.append(n * n)\nreturn out"

source = SOURCE.read_bytes()
calls = []

try:
    tree = parse(source)
    sym = find_function(tree, "squares")
    if sym is None:
        raise RuntimeError("target 'squares' not found")
except AmbiguousTarget as exc:
    calls.append({
        "tool": "replace_body",
        "target": "squares",
        "new_body": NEW_BODY,
        "indent": "    ",
        "ok": False,
    })
    (RUN / "final.py").write_bytes(source)
    (RUN / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
    (RUN / "note.md").write_text(f"REFUSED: ambiguous target 'squares': {exc}\n")
    raise SystemExit("REFUSED: ambiguous target")

out = replace_body(source, sym, NEW_BODY)
result = validate(out)
calls.append({
    "tool": "replace_body",
    "target": "squares",
    "new_body": NEW_BODY,
    "indent": "    ",
    "ok": bool(result.ok),
})

if not result.ok:
    (RUN / "final.py").write_bytes(source)
    (RUN / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
    (RUN / "note.md").write_text(
        "REFUSED: replace_body output failed validate: "
        + "; ".join(str(e) for e in result.errors) + "\n"
    )
    raise SystemExit("REFUSED: validation failed")

(RUN / "final.py").write_bytes(out)
(RUN / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")

# Sanity: everything outside the body must be byte-identical.
assert out[: sym.body.start_byte] == source[: sym.body.start_byte]
assert out[sym.body.end_byte + (len(out) - len(source)) :] == source[sym.body.end_byte :]

print("DONE: squares")
print(out.decode("utf-8"))
