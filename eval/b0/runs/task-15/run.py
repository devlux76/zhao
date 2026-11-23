"""Task 15 driver: two sequential replace_body edits to `step`.

All modifications go through the Glyphon spike surface only:
parse / find_function / replace_body / validate. final.py is written
as the exact bytes returned by the second replace_body.
"""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent.parent / "tasks" / "task-15" / "source.py"

source = SOURCE.read_bytes()
calls = []


def check_i1(before: bytes, after: bytes, sym, label: str) -> None:
    """I1: every byte outside sym.body is unchanged (suffix may shift)."""
    start, end = sym.body.start_byte, sym.body.end_byte
    assert before[:start] == after[:start], f"{label}: prefix changed (I1)"
    suffix = before[end:]
    assert after[len(after) - len(suffix):] == suffix, f"{label}: suffix changed (I1)"


# --- Edit 1: return x + 1 ---
tree = parse(source)
sym = find_function(tree, "step")
assert sym is not None, "target `step` not found"
body1 = "return x + 1"
out1 = replace_body(source, sym, body1)
check_i1(source, out1, sym, "edit1")
v1 = validate(out1)
assert v1.ok, f"edit1 failed validation: {v1.errors}"
calls.append({
    "tool": "replace_body",
    "target": "step",
    "new_body": body1,
    "indent": "    ",
    "ok": True,
})

# --- Edit 2: return x + 2 (reparse the post-image of edit 1) ---
tree2 = parse(out1)
sym2 = find_function(tree2, "step")
assert sym2 is not None, "target `step` not found after edit1"
body2 = "return x + 2"
out2 = replace_body(out1, sym2, body2)
check_i1(out1, out2, sym2, "edit2")
v2 = validate(out2)
assert v2.ok, f"edit2 failed validation: {v2.errors}"
calls.append({
    "tool": "replace_body",
    "target": "step",
    "new_body": body2,
    "indent": "    ",
    "ok": True,
})

# Final file must equal the second edit's post-image exactly.
(HERE / "final.py").write_bytes(out2)
(HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")

print("edit1 validate ok:", v1.ok)
print("edit2 validate ok:", v2.ok)
print("final bytes:", repr(out2))
