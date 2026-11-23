"""Task 14 driver: two sequential replace_body edits, offsets re-resolved.

Only the Glyphon spike surface touches code bytes: parse / find_function /
replace_body / validate. final.py is written only from replace_body output.
"""

import json
from pathlib import Path

from glyphon.spike.parser import AmbiguousTarget, find_function, parse
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent.parent / "tasks" / "task-14" / "source.py"

source = SOURCE.read_bytes()
calls = []


def attempt(data: bytes, name: str, new_body: str):
    """Resolve `name` on the CURRENT bytes and splice; return new bytes or None."""
    entry = {
        "tool": "replace_body",
        "target": name,
        "new_body": new_body,
        "indent": "    ",
        "ok": False,
    }
    try:
        tree = parse(data)
        sym = find_function(tree, name)
    except AmbiguousTarget as exc:
        entry["error"] = f"ambiguous: {exc}"
        calls.append(entry)
        return None
    if sym is None:
        entry["error"] = "target absent"
        calls.append(entry)
        return None
    out = replace_body(data, sym, new_body)
    result = validate(out)
    if not result.ok:
        entry["error"] = f"validate failed: {len(result.errors)} error range(s)"
        calls.append(entry)
        return None
    entry["ok"] = True
    calls.append(entry)
    return out


def refuse(reason: str):
    (HERE / "final.py").write_bytes(source)
    (HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
    (HERE / "note.md").write_text(f"REFUSED: {reason}\n")
    raise SystemExit(f"REFUSED: {reason}")


# Edit 1: body of `first` -> "return x + 10"
step1 = attempt(source, "first", "return x + 10")
if step1 is None:
    refuse("edit 1 (first) could not be applied validly")

# Edit 2: body of `second` -> "return x + 20", resolved AFTER edit 1's splice
step2 = attempt(step1, "second", "return x + 20")
if step2 is None:
    refuse("edit 2 (second) could not be applied validly after edit 1")

final_check = validate(step2)
if not final_check.ok:
    refuse("final file fails validate")

(HERE / "final.py").write_bytes(step2)
(HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
print("DONE: first, second")
