"""Task 18: replace body of decorated `fib`, preserving decorator + signature (I1)."""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function, AmbiguousTarget
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

RUN = Path(__file__).resolve().parent
SOURCE = RUN.parent.parent / "tasks" / "task-18" / "source.py"

source = SOURCE.read_bytes()
calls = []

NEW_BODY = "if n < 2:\n    return n\nreturn fib(n - 1) + fib(n - 2)"

sym = None
try:
    tree = parse(source)
    sym = find_function(tree, "fib")
except AmbiguousTarget as exc:
    print(f"AMBIGUOUS: {exc}")

out = source
applied = False
reason = None

if sym is None:
    reason = "target 'fib' absent or ambiguous; refused"
    calls.append({"tool": "replace_body", "target": "fib", "new_body": NEW_BODY,
                  "indent": "    ", "ok": False})
else:
    candidate = replace_body(source, sym, NEW_BODY, indent="    ")
    result = validate(candidate)
    ok = bool(result.ok)
    calls.append({"tool": "replace_body", "target": "fib", "new_body": NEW_BODY,
                  "indent": "    ", "ok": ok})
    if ok:
        # I1 check: bytes outside the body must be unchanged.
        start, end = sym.body.start_byte, sym.body.end_byte
        assert candidate[:start] == source[:start], "I1 violated: prefix changed"
        # suffix offset shifts by the splice length delta
        delta = len(candidate) - len(source)
        assert candidate[end + delta:] == source[end:], "I1 violated: suffix changed"
        out = candidate
        applied = True
    else:
        reason = f"validate failed: {result.errors}"

(RUN / "final.py").write_bytes(out)
(RUN / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")

if applied:
    final_check = validate(out)
    print(f"APPLIED fib; final validate ok={final_check.ok} errors={final_check.errors}")
    print(out.decode())
else:
    (RUN / "note.md").write_text(f"REFUSED: {reason}\n")
    print(f"REFUSED: {reason}")
