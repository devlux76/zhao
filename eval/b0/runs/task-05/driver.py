"""Task-05 driver: replace `classify`'s body via the Glyphon spike surface only.

Multi-line nested if/else; relative indentation must be preserved when
re-indented to the body's column.
"""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function, AmbiguousTarget
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent.parent / "tasks" / "task-05" / "source.py"

source = SOURCE.read_bytes()
calls = []

tree = parse(source)
try:
    sym = find_function(tree, "classify")
except AmbiguousTarget as exc:
    (HERE / "final.py").write_bytes(source)
    (HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
    (HERE / "note.md").write_text(f"REFUSED: ambiguous target 'classify': {exc}\n")
    raise SystemExit(1)

if sym is None:
    (HERE / "final.py").write_bytes(source)
    (HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
    (HERE / "note.md").write_text("REFUSED: target 'classify' not found\n")
    raise SystemExit(1)

new_body = (
    "if x > 0:\n"
    "    if x > 10:\n"
    "        return 2\n"
    "    else:\n"
    "        return 1\n"
    "else:\n"
    "    return 0"
)

try:
    out = replace_body(source, sym, new_body)
except Exception as exc:  # refused/failed attempt
    calls.append({"tool": "replace_body", "target": "classify",
                  "new_body": new_body, "indent": "    ", "ok": False})
    (HERE / "final.py").write_bytes(source)
    (HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
    (HERE / "note.md").write_text(f"REFUSED: replace_body failed: {exc}\n")
    raise SystemExit(1)

result = validate(out)
if not result.ok:
    calls.append({"tool": "replace_body", "target": "classify",
                  "new_body": new_body, "indent": "    ", "ok": False})
    (HERE / "final.py").write_bytes(source)
    (HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
    (HERE / "note.md").write_text(
        f"REFUSED: validate failed: {result.errors}\n")
    raise SystemExit(1)

# Bytes outside the body must be untouched (I1). The suffix shifts by the
# length delta of the splice.
delta = len(out) - len(source)
assert out[: sym.body.start_byte] == source[: sym.body.start_byte]
assert out[sym.body.end_byte + delta:] == source[sym.body.end_byte:]

# Exact expected result: nested structure re-indented to column 4,
# signature and trailing newline byte-identical.
expected = (
    b"def classify(x):\n"
    b"    if x > 0:\n"
    b"        if x > 10:\n"
    b"            return 2\n"
    b"        else:\n"
    b"            return 1\n"
    b"    else:\n"
    b"        return 0\n"
)
assert out == expected, f"unexpected output: {out!r}"

calls.append({"tool": "replace_body", "target": "classify",
              "new_body": new_body, "indent": "    ", "ok": True})

(HERE / "final.py").write_bytes(out)
(HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
print("validate ok:", result.ok)
print(out.decode("utf-8"))