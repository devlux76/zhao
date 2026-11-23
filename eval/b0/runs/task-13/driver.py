"""Task 13 driver: replace top-level helper's body via the Glyphon surface only.

All code modification goes through replace_body; final.py is written as the
exact bytes returned by it. No raw editing of source.py.
"""

import json
from pathlib import Path

from glyphon.spike.parser import AmbiguousTarget, find_function, parse
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

ROOT = Path(__file__).resolve().parents[4]
TASK_DIR = ROOT / "eval/b0/tasks/task-13"
RUN_DIR = ROOT / "eval/b0/runs/task-13"

TARGET = "helper"
NEW_BODY = "return 3"

source = (TASK_DIR / "source.py").read_bytes()
calls = []
note_lines = []


def refuse(reason: str) -> None:
    note_lines.append(f"REFUSED: {reason}")
    calls.append(
        {
            "tool": "replace_body",
            "target": TARGET,
            "new_body": NEW_BODY,
            "indent": "    ",
            "ok": False,
        }
    )
    (RUN_DIR / "final.py").write_bytes(source)  # untouched source
    (RUN_DIR / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
    (RUN_DIR / "note.md").write_text("\n".join(note_lines) + "\n")
    print(f"REFUSED: {reason}")


tree = parse(source)
try:
    sym = find_function(tree, TARGET)
except AmbiguousTarget as exc:
    refuse(f"find_function raised AmbiguousTarget: {exc}")
    raise SystemExit(0)

if sym is None:
    refuse(f"no top-level function named {TARGET!r} found")
    raise SystemExit(0)

print(f"target: {sym.name} kind={sym.kind} range={sym.range} body={sym.body}")
print(f"body bytes being replaced: {source[sym.body.start_byte:sym.body.end_byte]!r}")

# Sanity: the resolved symbol must be the TOP-LEVEL helper (line 6), not the
# nested one inside outer. Its definition starts after outer's definition.
outer_sym = find_function(tree, "outer")
assert outer_sym is not None
assert sym.range.start_byte >= outer_sym.range.end_byte, "resolved nested helper!"

out = replace_body(source, sym, NEW_BODY)
result = validate(out)
print(f"validate: ok={result.ok} errors={result.errors}")

# Invariant I1: every byte outside sym.body is unchanged.
start, end = sym.body.start_byte, sym.body.end_byte
tail_len = len(source) - end
assert out[:start] == source[:start], "prefix bytes changed"
assert out[len(out) - tail_len:] == source[end:], "suffix bytes changed"

# outer and its nested helper are entirely in the preserved prefix.
outer_bytes = source[outer_sym.range.start_byte:outer_sym.range.end_byte]
assert outer_bytes in out, "outer definition was altered"
assert b"def helper():\n        return 1" in out, "nested helper was altered"

calls.append(
    {
        "tool": "replace_body",
        "target": TARGET,
        "new_body": NEW_BODY,
        "indent": "    ",
        "ok": result.ok,
    }
)
(RUN_DIR / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")

if not result.ok:
    refuse(f"replace_body output failed validate: {result.errors}")
    raise SystemExit(0)

(RUN_DIR / "final.py").write_bytes(out)
(RUN_DIR / "note.md").write_text(
    "Applied: replaced top-level `helper` body with `return 3` via replace_body.\n"
    "Nested `helper` inside `outer` and `outer` itself untouched (I1 byte checks passed).\n"
    "validate(out).ok == True.\n"
)
print("DONE")
print(out.decode("utf-8"))
