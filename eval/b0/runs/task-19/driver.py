"""Task 19 driver: attempt invalid body, detect via validate, recover.

All edits go through the Glyphon spike surface only. final.py is written
as the exact bytes returned by replace_body.
"""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

ROOT = Path(__file__).resolve().parents[4]
TASK = ROOT / "eval/b0/tasks/task-19"
RUN = Path(__file__).resolve().parent

source = (TASK / "source.py").read_bytes()
calls = []

# Baseline: source must be valid.
base = validate(source)
print(f"baseline validate: ok={base.ok} errors={base.errors}")
assert base.ok

tree = parse(source)
sym = find_function(tree, "broken")
assert sym is not None, "target 'broken' not found"

# Attempt 1: the requested (syntactically invalid) body.
invalid_body = "return x +"
out1 = replace_body(source, sym, invalid_body)
v1 = validate(out1)
print(f"attempt 1 (invalid body): ok={v1.ok} errors={v1.errors}")
calls.append({
    "tool": "replace_body",
    "target": "broken",
    "new_body": invalid_body,
    "indent": "    ",
    "ok": True,  # splice was applied; validate then reported ok=False
})
assert not v1.ok, "expected validate to reject the invalid body"

# Recovery: restore the original valid body via the surface.
#
# NOTE: re-parsing out1 is NOT usable for the splice: tree-sitter's error
# recovery wraps the invalid body in an ERROR node and leaves `block` as an
# empty range, so find_function(out1) yields a degenerate body and splicing
# there would append, not replace. Instead we reuse the ORIGINAL symbol
# (valid body range from the valid source) and splice the valid body back
# into the original source bytes.
out2 = replace_body(source, sym, "return x")
v2 = validate(out2)
print(f"attempt 2 (recovery): ok={v2.ok} errors={v2.errors}")
calls.append({
    "tool": "replace_body",
    "target": "broken",
    "new_body": "return x",
    "indent": "    ",
    "ok": True,
})
assert v2.ok, "recovery must produce a valid file"

# final.py = exact output of the last replace_body.
(RUN / "final.py").write_bytes(out2)
print(f"final bytes identical to source: {out2 == source}")

(RUN / "calls.json").write_text(json.dumps(calls, indent=2) + "\n")
print("wrote final.py and calls.json")
