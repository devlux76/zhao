"""Task 07 driver: replace body of `bump`, preserving surrounding comments.

All code modification goes through the Glyphon spike surface
(parse / find_function / replace_body / validate). final.py is written
only as the exact bytes returned by replace_body.
"""

import json
from pathlib import Path

from glyphon.spike.parser import AmbiguousTarget, find_function, parse
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

RUN = Path(__file__).resolve().parent
TASK = RUN.parent.parent / "tasks" / "task-07"
SOURCE = TASK / "source.py"
NEW_BODY = "return x + 2"

calls = []


def record(target, new_body, ok):
    calls.append(
        {"tool": "replace_body", "target": target, "new_body": new_body,
         "indent": "    ", "ok": ok}
    )


def save_calls():
    (RUN / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")


def refuse(reason):
    record("bump", NEW_BODY, False)
    save_calls()
    (RUN / "final.py").write_bytes(SOURCE.read_bytes())
    (RUN / "note.md").write_text(f"# Task 07 — REFUSED\n\n{reason}\n")
    print(f"REFUSED bump: {reason}")


source = SOURCE.read_bytes()
tree = parse(source)
try:
    sym = find_function(tree, "bump")
except AmbiguousTarget as exc:
    refuse(f"AmbiguousTarget: {exc}")
    raise SystemExit(0)

if sym is None:
    refuse("find_function returned None: no top-level function named 'bump'.")
    raise SystemExit(0)

print(f"body range: {sym.body.start_byte}..{sym.body.end_byte}")
print(f"body bytes: {source[sym.body.start_byte:sym.body.end_byte]!r}")

out = replace_body(source, sym, NEW_BODY)
result = validate(out)
print(f"validate ok={result.ok} errors={result.errors}")

# Invariant I1: every byte outside the body splice must be unchanged.
outside_ok = out.startswith(source[: sym.body.start_byte]) and out.endswith(
    source[sym.body.end_byte:]
)

# Task-specific check: both comments byte-identical.
comment_above = b"# keep this comment above the definition\n"
comment_trailing = b"# keep this trailing comment\n"
comments_ok = comment_above in out and out.endswith(comment_trailing)

if not (result.ok and outside_ok and comments_ok):
    record("bump", NEW_BODY, False)
    save_calls()
    (RUN / "final.py").write_bytes(source)
    (RUN / "note.md").write_text(
        "# Task 07 — REFUSED\n\n"
        f"replace_body output rejected: validate.ok={result.ok}, "
        f"outside-bytes preserved={outside_ok}, comments preserved={comments_ok}.\n"
    )
    print("REFUSED bump: splice output failed validation/preservation checks")
    raise SystemExit(0)

record("bump", NEW_BODY, True)
save_calls()
(RUN / "final.py").write_bytes(out)
print("DONE bump")
print("--- final.py ---")
print(out.decode("utf-8"))
