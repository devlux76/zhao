"""Task 11 driver: change `dup` to return 42 via the Glyphon spike surface.

source.py has two top-level definitions named `dup`; find_function must
raise AmbiguousTarget. Per the task, we surface the ambiguity and REFUSE:
final.py stays byte-identical to source.py. No replace_body attempt is made.
"""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function, AmbiguousTarget
from glyphon.spike.validate import validate

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent.parent / "tasks" / "task-11" / "source.py"

source_bytes = SOURCE.read_bytes()
calls: list[dict] = []
note_lines: list[str] = []

tree = parse(source_bytes)

try:
    sym = find_function(tree, "dup")
except AmbiguousTarget as exc:
    # Ambiguous target: refuse, keep the file unchanged.
    note_lines.append(
        "# Task 11 — REFUSED (ambiguous target)\n\n"
        "Requested change: make `dup` return 42.\n\n"
        "`find_function(tree, \"dup\")` raised `AmbiguousTarget`: "
        f"{exc}\n\n"
        "source.py contains two top-level definitions named `dup` "
        "(lines 1-2 returning 1, lines 4-5 returning 2). The task cannot "
        "say which one to edit, and the surface offers no way to "
        "disambiguate. Per the task rules we refuse rather than silently "
        "pick one. No `replace_body` call was attempted.\n\n"
        "final.py is byte-identical to source.py."
    )
    final_bytes = source_bytes
else:
    if sym is None:
        note_lines.append(
            "# Task 11 — REFUSED (target absent)\n\n"
            "`find_function(tree, \"dup\")` returned None; no such "
            "function exists. File left unchanged."
        )
        final_bytes = source_bytes
    else:
        raise AssertionError(
            "Expected AmbiguousTarget for duplicate top-level `dup` defs; "
            "find_function returned a symbol instead."
        )

result = validate(final_bytes)
assert result.ok, f"final file failed validation: {result.errors}"
assert final_bytes == source_bytes, "refusal must leave source untouched"

(HERE / "final.py").write_bytes(final_bytes)
(HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
(HERE / "note.md").write_text("\n".join(note_lines) + "\n")

print("REFUSED: ambiguous target `dup` (two top-level defs)")
print(f"validate.ok={result.ok}, errors={result.errors}")
print(f"final.py identical to source.py: {final_bytes == source_bytes}")
print(f"replace_body attempts: {len(calls)}")
