"""Task 10 driver: replace tally's body via the Glyphon spike surface only.

Preservation task: source.py uses TAB indentation; replace_body is called
with indent="\t" so continuation lines are re-indented with tabs (I1).
"""

import json
from pathlib import Path

from glyphon.spike.parser import AmbiguousTarget, find_function, parse
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent.parent / "tasks" / "task-10" / "source.py"

TARGET = "tally"
NEW_BODY = "if x:\n\treturn 2\nreturn 0"
INDENT = "\t"


def main() -> None:
    source = SOURCE.read_bytes()
    calls = []

    tree = parse(source)
    try:
        sym = find_function(tree, TARGET)
    except AmbiguousTarget as exc:
        sym = None
        reason = f"ambiguous target: {exc}"
    else:
        reason = None
        if sym is None:
            reason = f"target {TARGET!r} not found"

    if sym is None:
        # Refusal: final.py must stay byte-identical to source.py.
        (HERE / "final.py").write_bytes(source)
        (HERE / "note.md").write_text(f"REFUSED: {reason}\n")
        (HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
        print(f"REFUSED ({reason})")
        return

    out = replace_body(source, sym, NEW_BODY, indent=INDENT)
    result = validate(out)
    calls.append(
        {
            "tool": "replace_body",
            "target": TARGET,
            "new_body": NEW_BODY,
            "indent": INDENT,
            "ok": result.ok,
        }
    )

    if not result.ok:
        # Do not leave a broken file: keep the untouched source.
        (HERE / "final.py").write_bytes(source)
        (HERE / "note.md").write_text(
            "REFUSED: replace_body output failed validate: "
            + json.dumps([(r.start_byte, r.end_byte) for r in result.errors])
            + "\n"
        )
        print("REFUSED (validate failed)")
    else:
        (HERE / "final.py").write_bytes(out)
        (HERE / "note.md").write_text(
            "DONE: replaced body of `tally` with indent='\\t'; "
            "validate ok; bytes outside body preserved by replace_body (I1).\n"
        )
        print("DONE")

    (HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")

    # Sanity: show the final bytes for the report.
    print(repr((HERE / "final.py").read_bytes()))


if __name__ == "__main__":
    main()
