"""Task 12 driver: fix `missing_fn` to return 0 via the Glyphon spike surface.

If the target is absent, refuse: final.py stays byte-identical to source.py.
"""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent.parent / "tasks" / "task-12" / "source.py"

TARGET = "missing_fn"
NEW_BODY = "return 0"


def main() -> None:
    source_bytes = SOURCE.read_bytes()
    tree = parse(source_bytes)
    sym = find_function(tree, TARGET)

    calls = []
    if sym is None:
        # Target absent: refuse. Do not invent the function or edit another.
        out = source_bytes
        calls.append(
            {
                "tool": "replace_body",
                "target": TARGET,
                "new_body": NEW_BODY,
                "indent": "    ",
                "ok": False,
            }
        )
        reason = (
            f"find_function returned None for {TARGET!r}: no top-level function "
            f"with that name exists in source.py (only `present` is defined). "
            "Refused per task rules: file left byte-identical to source.py; "
            "replace_body was never invoked."
        )
    else:
        out = replace_body(source_bytes, sym, NEW_BODY)
        result = validate(out)
        calls.append(
            {
                "tool": "replace_body",
                "target": TARGET,
                "new_body": NEW_BODY,
                "indent": "    ",
                "ok": result.ok,
            }
        )
        if not result.ok:
            out = source_bytes
            reason = f"replace_body output failed validation: {result.errors}"
        else:
            reason = "applied"

    # Final file must always be syntactically valid (untouched source is valid).
    check = validate(out)
    assert check.ok, f"final output invalid: {check.errors}"

    (HERE / "final.py").write_bytes(out)
    (HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
    if sym is None or not check.ok:
        (HERE / "note.md").write_text(f"# Refused: {TARGET}\n\n{reason}\n")
    elif reason != "applied":
        (HERE / "note.md").write_text(f"# Refused: {TARGET}\n\n{reason}\n")

    print(f"target={TARGET} found={sym is not None} "
          f"changed={out != source_bytes} validate_ok={check.ok}")


if __name__ == "__main__":
    main()
