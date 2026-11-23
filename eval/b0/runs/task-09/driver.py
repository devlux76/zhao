"""Task 09 driver: replace incr's body via the Glyphon spike surface only.

Preservation check (I1): every byte outside incr's body — including the
emoji in banner — must be byte-identical to the source.
"""

import json
from pathlib import Path

from glyphon.spike.parser import parse, find_function, AmbiguousTarget
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent.parent / "tasks" / "task-09" / "source.py"
TARGET = "incr"
NEW_BODY = "return x + 2"

src = SOURCE.read_bytes()
calls = []


def attempt(name, new_body):
    tree = parse(src)
    try:
        sym = find_function(tree, name)
    except AmbiguousTarget as e:
        calls.append({"tool": "replace_body", "target": name,
                      "new_body": new_body, "indent": "    ", "ok": False})
        raise SystemExit(f"REFUSED: ambiguous target {name}: {e}")
    if sym is None:
        calls.append({"tool": "replace_body", "target": name,
                      "new_body": new_body, "indent": "    ", "ok": False})
        raise SystemExit(f"REFUSED: target {name} absent")
    out = replace_body(src, sym, new_body)
    calls.append({"tool": "replace_body", "target": name,
                  "new_body": new_body, "indent": "    ", "ok": True})
    return sym, out


sym, out = attempt(TARGET, NEW_BODY)

# I1: bytes outside the spliced body are unchanged.
start, end = sym.body.start_byte, sym.body.end_byte
spliced_len = len(NEW_BODY.encode("utf-8"))
assert out[:start] == src[:start], "prefix bytes changed"
assert out[start + spliced_len:] == src[end:], "suffix bytes changed"
# Emoji explicitly intact.
assert "🚀".encode("utf-8") in out, "emoji lost"
assert b'def banner():\n    return "launch \xf0\x9f\x9a\x80 ready"\n' in out

v = validate(out)
assert v.ok, f"validation failed: {v.errors}"

(HERE / "final.py").write_bytes(out)
(HERE / "calls.json").write_text(json.dumps(calls, indent=2) + "\n", encoding="utf-8")
print("applied:", TARGET, "| validate ok:", v.ok, "| I1 preserved")
