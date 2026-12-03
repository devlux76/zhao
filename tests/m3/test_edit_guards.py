"""Edit-guard regressions from the PR #197 review: body-vs-definition detection
for replace_body, and per-language rename target names."""

import pytest

from zhao.edit_guard import full_definition_name, prepare_replace
from zhao.mcp_surface import _bad_new_name

SRC = b"def outer(x):\n    return x\n"
SYM = {"name_path": "outer", "start_byte": 0, "end_byte": len(SRC) - 1,
       "body_start": 18, "body_end": len(SRC) - 1}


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
