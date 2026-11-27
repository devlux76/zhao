"""Bug 914582b (Codex re-review): the body text exactly as inspect returns it
(the indexed body slice) must round-trip byte-identically through
replace_body, for Elixir and Python, including a body with a space-only line.
Bare dedented code (the agent convention) still splices relative to the body
column. The dogfood oracle's splice port must agree with the engine.

Hermetic: tmp_path repos via the M2 ``build_indexed_repo`` factory.
"""

import pytest

from eval.dogfood import oracle as oracle_mod
from m2.conftest import build_indexed_repo  # noqa: F401 (imported fixture)
from zhao.read import inspect_symbol
from zhao.write import apply_replace_body, preview_replace_body

EXACT_CASES = [
    pytest.param(
        "m.ex",
        b"defmodule M do\n  def f do\n    a = 1\n    a\n  end\nend\n",
        "M/f/0",
        id="elixir-multiline",
    ),
    pytest.param(
        "m.ex",
        b"defmodule M do\n  def g do\n    a = 1\n    \n    a\n  end\nend\n",
        "M/g/0",
        id="elixir-space-only-line",
    ),
    pytest.param(
        "m.py",
        b"def f():\n    a = 1\n    a\n",
        "f",
        id="python-multiline",
    ),
    pytest.param(
        "m.py",
        b"def g():\n    a = 1\n    \n    return a\n",
        "g",
        id="python-space-only-line",
    ),
]


def _exact_body(repo, path, name_path, source):
    sym = inspect_symbol(repo, name_path, path)
    assert sym is not None
    return sym, source[sym["body_start"] : sym["body_end"]].decode("utf-8")


@pytest.mark.parametrize(("path", "source", "name_path"), EXACT_CASES)
def test_exact_indexed_body_round_trips_byte_identically(
    build_indexed_repo, path, source, name_path
):
    repo = build_indexed_repo({path: source})
    sym, body = _exact_body(repo, path, name_path, source)

    preview = preview_replace_body(repo, path, name_path, body)

    assert preview.ok is True, preview.validation.errors
    assert preview.new_source == source
    assert preview.bytes_changed == 0
    assert oracle_mod.splice(source, sym["body_start"], sym["body_end"], body) == source


@pytest.mark.parametrize(("path", "source", "name_path"), EXACT_CASES)
def test_exact_indexed_body_apply_is_a_journal_free_noop(
    build_indexed_repo, path, source, name_path
):
    repo = build_indexed_repo({path: source})
    _sym, body = _exact_body(repo, path, name_path, source)

    result = apply_replace_body(repo, path, name_path, body)

    assert result.applied is True
    assert result.bytes_changed == 0
    assert (repo.root / path).read_bytes() == source
