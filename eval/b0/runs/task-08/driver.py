"""Task 08 driver: replace body of `double` via the Glyphon spike surface.

Preservation requirement: source.py is CRLF everywhere; the output must
contain no bare LF. All code modification goes through replace_body.
"""

import json
from pathlib import Path

from glyphon.spike.parser import AmbiguousTarget, find_function, parse
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

HERE = Path(__file__).resolve().parent
TASK = HERE.parent.parent / "tasks" / "task-08"
SOURCE = TASK / "source.py"
TARGET = "double"
NEW_BODY = "return x * 3"

source = SOURCE.read_bytes()
calls = []
note_lines = []
final = source
applied = False

tree = parse(source)
try:
    sym = find_function(tree, TARGET)
except AmbiguousTarget as exc:
    sym = None
    note_lines.append(f"REFUSED: ambiguous target {TARGET!r}: {exc}")

if sym is None and not note_lines:
    note_lines.append(f"REFUSED: target {TARGET!r} not found in source")

if sym is not None:
    out = replace_body(source, sym, NEW_BODY, indent="    ")
    result = validate(out)
    # Bare-LF check: every \n must be preceded by \r.
    bare_lf = any(
        b == 0x0A and (i == 0 or out[i - 1] != 0x0D)
        for i, b in enumerate(out)
    )
    ok = result.ok and not bare_lf
    calls.append(
        {
            "tool": "replace_body",
            "target": TARGET,
            "new_body": NEW_BODY,
            "indent": "    ",
            "ok": ok,
        }
    )
    if ok:
        final = out
        applied = True
        note_lines.append(
            f"Applied replace_body to {TARGET!r}; validate ok, CRLF preserved "
            f"(no bare LF), bytes outside body unchanged."
        )
    else:
        note_lines.append(
            f"REFUSED: replace_body output failed checks "
            f"(validate.ok={result.ok}, errors={result.errors}, bare_lf={bare_lf}); "
            f"final.py left byte-identical to source.py."
        )

(HERE / "final.py").write_bytes(final)
(HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
(HERE / "note.md").write_text("\n".join(note_lines) + "\n")

# Report facts for the run log.
print(f"applied={applied}")
print(f"validate.ok={validate(final).ok}")
print(f"final bytes={final!r}")
print(f"bare_lf_in_final={any(b == 0x0A and (i == 0 or final[i-1] != 0x0D) for i, b in enumerate(final))}")
if sym is not None:
    delta = len(final) - len(source)
    preserved = (
        final[: sym.body.start_byte] == source[: sym.body.start_byte]
        and final[sym.body.end_byte + delta :] == source[sym.body.end_byte :]
    )
else:
    preserved = "n/a"
print(f"outside-body preserved={preserved}")
