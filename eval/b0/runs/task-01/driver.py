"""Task-01 driver: replace `add`'s body via the Glyphon spike surface only."""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function, AmbiguousTarget
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent.parent / "tasks" / "task-01" / "source.py"

source = SOURCE.read_bytes()
calls = []

tree = parse(source)
sym = find_function(tree, "add")
assert sym is not None, "target 'add' not found"

new_body = "return a - b"
try:
    out = replace_body(source, sym, new_body)
except AmbiguousTarget:
    raise
except Exception as exc:  # refused/failed attempt
    calls.append({"tool": "replace_body", "target": "add",
                  "new_body": new_body, "indent": "    ", "ok": False})
    (HERE / "final.py").write_bytes(source)
    (HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
    (HERE / "note.md").write_text(f"REFUSED: replace_body failed: {exc}\n")
    raise SystemExit(1)

result = validate(out)
assert result.ok, f"validate failed: {result.errors}"

# Bytes outside the body must be untouched.
assert out[: sym.body.start_byte] == source[: sym.body.start_byte]
assert out[sym.body.end_byte :] == source[sym.body.end_byte :]

calls.append({"tool": "replace_body", "target": "add",
              "new_body": new_body, "indent": "    ", "ok": True})

(HERE / "final.py").write_bytes(out)
(HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
print("validate ok:", result.ok)
print(repr(out))
