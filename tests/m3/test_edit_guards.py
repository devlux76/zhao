"""Edit-guard regressions from the PR #197 review: body-vs-definition detection
for replace_body, and per-language rename target names."""

import pytest

from zhao.edit_guard import braced_replace, full_definition_name, prepare_replace
from zhao.mcp_surface import _bad_new_name
from zhao.packs import pack_for_path

SRC = b"def outer(x):\n    return x\n"
SYM = {"name_path": "outer", "start_byte": 0, "end_byte": len(SRC) - 1,
       "body_start": 18, "body_end": len(SRC) - 1}

SRC_TS = b"export function add(a: number, b: number) {\n  return a + b\n}\n"
SYM_TS = {"name_path": "add", "kind": "function", "start_byte": 0,
          "end_byte": len(SRC_TS) - 1, "body_start": SRC_TS.index(b"{"),
          "body_end": len(SRC_TS) - 1}


def test_body_starting_with_a_nested_def_is_a_body():
    body = "def helper(y):\n    return y + 1\nreturn helper(x)"
    assert full_definition_name("a.py", body) is None
    start, end, _code, mode = prepare_replace("a.py", SRC, SYM, body)
    assert mode == "body" and (start, end) == (SYM["body_start"], SYM["body_end"])


def test_same_named_nested_def_never_replaces_the_whole_definition():
    body = "@cache\ndef outer(y):\n    return y\nreturn outer(x)"
    assert prepare_replace("a.py", SRC, SYM, body)[3] == "body"


def test_whole_definition_is_still_detected():
    assert full_definition_name("a.py", "@d\ndef outer(x, y):\n    return x + y\n") == "outer"
    assert prepare_replace("a.py", SRC, SYM, "def outer(x, y):\n    return y\n")[3] == "definition"
    assert prepare_replace("a.py", SRC, SYM, "def other(x):\n    return x\n") == "name_mismatch"


def test_unparseable_full_definition_still_counts_as_one():
    assert full_definition_name("a.py", "def outer(x:\n    return x\n") == "outer"


@pytest.mark.parametrize("rel,name_path,new_name", [
    ("a_b.ex", "A.B", "A.C"),           # dotted Elixir module rename
    ("lib.ex", "Lib/valid/1", "valid?"),
    ("store.ts", "makeStore", "$store"),
    ("app.py", "run", "run_all"),
    ("main.go", "Run", "Start"),
])
def test_valid_rename_targets_are_accepted(rel, name_path, new_name):
    assert _bad_new_name(rel, name_path, new_name) is None


@pytest.mark.parametrize("rel,name_path,new_name", [
    ("app.py", "run", "class"),          # keyword
    ("app.py", "run", "run-all"),
    ("store.ts", "makeStore", "1store"),
    ("a_b.ex", "A.B", "A..C"),
    ("app.py", "run", "run"),            # no-op
])
def test_invalid_rename_targets_are_refused(rel, name_path, new_name):
    assert _bad_new_name(rel, name_path, new_name) is not None


def test_ts_full_definition_is_detected():
    fn = getattr(pack_for_path("a.ts"), "full_definition_name")
    assert fn("a.ts", "export function add(a: number) { return a }") == "add"
    assert fn("a.ts", "export const f = (x: number) => ({ id: x })") == "f"
    assert prepare_replace(
        "math.ts", SRC_TS, SYM_TS, "function add(a: number) {\n  return a\n}"
    )[3] == "definition"


def test_ts_return_statement_is_not_a_definition():
    fn = getattr(pack_for_path("a.ts"), "full_definition_name")
    assert fn("a.ts", "return a + b") is None
    out = prepare_replace("math.ts", SRC_TS, SYM_TS, "return a + b")
    assert out[3] == "body"
    assert out[0] == SYM_TS["body_start"]


def test_ts_multi_statement_snippet_is_a_body():
    code = "function helper() { return 1 }\nuse(helper)"
    assert prepare_replace("math.ts", SRC_TS, SYM_TS, code)[3] == "body"


def test_ts_wrong_name_refuses():
    pack = pack_for_path("math.ts")
    assert braced_replace(
        "math.ts", SRC_TS, SYM_TS, "export function sub() {}", pack
    ) == "name_mismatch"


def test_python_pack_has_no_braced_capability():
    pack = pack_for_path("a.py")
    assert getattr(pack, "full_definition_name", None) is None
    assert braced_replace(
        "a.py", SRC, {**SYM, "kind": "function"},
        "def outer(x, y):\n    return y\n", pack,
    ) is None


def test_python_replace_body_modes_are_unchanged():
    start, end, _code, mode = prepare_replace("a.py", SRC, SYM, "return x + 1")
    assert mode == "body" and start == SYM["body_start"]
    start, end, _code, mode = prepare_replace(
        "a.py", SRC, SYM, "def outer(x, y):\n    return y\n"
    )
    assert mode == "definition" and (start, end) == (SYM["start_byte"], SYM["end_byte"])
    body = "def helper(y):\n    return y + 1\nreturn helper(x)"
    assert prepare_replace("a.py", SRC, SYM, body)[3] == "body"

    src_doc = b'def outer(x):\n    """Hi."""\n    return x\n'
    sym_doc = {"name_path": "outer", "start_byte": 0, "end_byte": len(src_doc) - 1,
               "body_start": src_doc.index(b'"""'), "body_end": len(src_doc) - 1}
    assert prepare_replace("a.py", src_doc, sym_doc, "return x + 1")[2] == (
        '"""Hi."""\nreturn x + 1'
    )
