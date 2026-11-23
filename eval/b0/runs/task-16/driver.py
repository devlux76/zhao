"""Task 16 driver: replace body of `noop` with `pass` via the Glyphon spike surface."""
import json
import sys
from pathlib import Path

from glyphon.spike.parser import parse, find_function, AmbiguousTarget
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

ROOT = Path(__file__).resolve().parents[4]  # repo root
SRC = ROOT / "eval/b0/tasks/task-16/source.py"
OUT = Path(__file__).resolve().parent

source_bytes = SRC.read_bytes()
calls = []

tree = parse(source_bytes)
sym = find_function(tree, "noop")
if sym is None:
    (OUT / "final.py").write_bytes(source_bytes)
    (OUT / "calls.json").write_text(json.dumps(calls, indent=2))
    (OUT / "note.md").write_text("REFUSED: target `noop` not found.\n")
    print("REFUSED: noop absent")
    sys.exit(0)

new_body = "pass"
try:
    out = replace_body(source_bytes, sym, new_body)
except AmbiguousTarget as exc:
    (OUT / "final.py").write_bytes(source_bytes)
    calls.append({"tool": "replace_body", "target": "noop", "new_body": new_body,
                  "indent": "    ", "ok": False})
    (OUT / "calls.json").write_text(json.dumps(calls, indent=2))
    (OUT / "note.md").write_text(f"REFUSED: ambiguous target: {exc}\n")
    print(f"REFUSED: {exc}")
    sys.exit(0)

result = validate(out)
calls.append({"tool": "replace_body", "target": "noop", "new_body": new_body,
              "indent": "    ", "ok": bool(result.ok)})
(OUT / "calls.json").write_text(json.dumps(calls, indent=2))

if not result.ok:
    (OUT / "final.py").write_bytes(source_bytes)
    (OUT / "note.md").write_text(
        "REFUSED: replace_body output failed validate: "
        + repr([str(e) for e in result.errors]) + "\n")
    print("REFUSED: validation failed")
    sys.exit(0)

# Signature / non-body bytes must be preserved; replace_body guarantees that,
# but assert the untouched prefix matches.
assert out.startswith(b"def noop(x):\n"), "signature changed"

(OUT / "final.py").write_bytes(out)
print("DONE noop; validate.ok =", result.ok)
print(out.decode())
