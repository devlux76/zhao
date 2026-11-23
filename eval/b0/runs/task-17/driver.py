"""Driver for task-17: replace parse_int body with a try/except block.

All edits go through the Glyphon spike surface only.
"""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function, AmbiguousTarget
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

RUN_DIR = Path(__file__).resolve().parent
SOURCE = RUN_DIR.parent.parent / "tasks" / "task-17" / "source.py"

TARGET = "parse_int"
NEW_BODY = (
    "try:\n"
    "    return int(text)\n"
    "except ValueError:\n"
    "    return 0"
)

source_bytes = SOURCE.read_bytes()
calls = []
note = None
final = source_bytes  # refusal default: byte-identical source

tree = parse(source_bytes)
try:
    sym = find_function(tree, TARGET)
except AmbiguousTarget as exc:
    sym = None
    note = f"REFUSED: ambiguous target {TARGET!r}: {exc}"

if note is None and sym is None:
    note = f"REFUSED: target {TARGET!r} not found in source"

if note is None:
    out = replace_body(source_bytes, sym, NEW_BODY)
    result = validate(out)
    calls.append(
        {
            "tool": "replace_body",
            "target": TARGET,
            "new_body": NEW_BODY,
            "indent": "    ",
            "ok": bool(result.ok),
        }
    )
    if result.ok:
        final = out
    else:
        note = (
            "REFUSED: replace_body output failed validate: "
            f"{[(r.start_byte, r.end_byte) for r in result.errors]}"
        )

(RUN_DIR / "final.py").write_bytes(final)
(RUN_DIR / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
if note:
    (RUN_DIR / "note.md").write_text(note + "\n")

print("status:", "REFUSED" if note else "DONE")
print("target:", TARGET)
print("validate(final).ok:", validate(final).ok)
print("--- final.py ---")
print(final.decode("utf-8"))
