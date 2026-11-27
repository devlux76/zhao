"""Bug c61c8fc: delete spliced from the def token's COLUMN, not from the
start of its line, so removing an INDENTED definition left its indentation
behind. Mid-file the function and its blank separator collapsed into a
whitespace-only line (the reported E2E: an Elixir two-space ``def ..., do:
:atom`` between blank lines); at the end of a file with no final newline the
residual space moved onto the module's closing ``end``. The fix deletes
whole lines — the single preceding blank separator is consumed from the line
boundary — and touches nothing else, so neighbours and the final-newline
state survive byte-for-byte.

Hermetic tmp_path repos. The Elixir fixtures mirror the reported shape
(dotted module under a ``test/`` path): there the def-head self-use site
stays unresolved, exactly as in the E2E where ``uses`` returned [].
"""

import pytest

from m2.conftest import build_indexed_repo  # noqa: F401 (imported fixture)
from m3.write_ops_util import _sha
from zhao.read import uses
from zhao.write import apply_delete, preview_delete

PATH = "test/ledger/stats_test.exs"
NP = "Ledger.StatsTest/unused_telemetry_label/0"

# The E2E fixture: two-space-indented one-line def, one blank line before
# it and one after, final newline present.
EDITED = (
    b"defmodule Ledger.StatsTest do\n"
    b"  use ExUnit.Case, async: true\n"
    b"  alias Ledger.Stats\n"
    b"\n"
    b"  def unused_telemetry_label, do: :battery_charge\n"
    b"\n"
    b'  test "full utilization is rested, not tired (load normalized by cores)" do\n'
    b"    assert Stats.state_of(nil, 6.0, 12) == :rested\n"
    b"  end\n"
    b"end\n"
)
# Ground truth: the same file without the inserted def and its separator.
ORIGINAL = (
    b"defmodule Ledger.StatsTest do\n"
    b"  use ExUnit.Case, async: true\n"
    b"  alias Ledger.Stats\n"
    b"\n"
    b'  test "full utilization is rested, not tired (load normalized by cores)" do\n'
    b"    assert Stats.state_of(nil, 6.0, 12) == :rested\n"
    b"  end\n"
    b"end\n"
)

TAIL_PATH = "test/ledger/tail_test.exs"
TAIL_NP = "Ledger.TailTest/unused_telemetry_label/0"

# The last function in the file; module end carries NO final newline.
TAIL_EDITED = (
    b"defmodule Ledger.TailTest do\n"
    b"  use ExUnit.Case\n"
    b"\n"
    b'  test "keeps running" do\n'
    b"    assert :ok\n"
    b"  end\n"
    b"\n"
    b"  def unused_telemetry_label, do: :battery_charge\n"
    b"end"
)
TAIL_ORIGINAL = (
    b"defmodule Ledger.TailTest do\n"
    b"  use ExUnit.Case\n"
    b"\n"
    b'  test "keeps running" do\n'
    b"    assert :ok\n"
    b"  end\n"
    b"end"
)


def _added_lines(diff: str) -> list[str]:
    return [
        ln[1:] for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++")
    ]


def _space_only_lines(data: bytes) -> list[bytes]:
    return [ln for ln in data.split(b"\n") if ln and not ln.strip()]


@pytest.fixture
def ex_repo(build_indexed_repo):
    return build_indexed_repo({PATH: EDITED})


# --- the reported Elixir cases ----------------------------------------------


def test_delete_preview_restores_original_bytes_middle_of_file(ex_repo):
    assert uses(ex_repo, NP, file=PATH) == []  # the E2E precondition
    res = preview_delete(ex_repo, PATH, NP)

    assert res.ok is True, res.error_code
    assert res.validation.ok is True
    assert res.new_source == ORIGINAL  # byte-exact: no space-only line left
    assert res.bytes_changed > 0
    # git diff --check cleanliness: no added line carries trailing whitespace
    assert all(ln == ln.rstrip() for ln in _added_lines(res.diff)), res.diff
    assert (ex_repo.root / PATH).read_bytes() == EDITED  # preview never mutates


def test_delete_preview_with_pinned_revision_is_the_same_splice(ex_repo):
    res = preview_delete(ex_repo, PATH, NP, revision=_sha(EDITED))

    assert res.ok is True, res.error_code
    assert res.new_source == ORIGINAL


def test_delete_apply_writes_restored_bytes_and_final_newline(ex_repo):
    target = ex_repo.root / PATH
    p = preview_delete(ex_repo, PATH, NP)
    assert p.ok is True, p.error_code
    res = apply_delete(ex_repo, PATH, NP)

    assert res.applied is True
    assert target.read_bytes() == ORIGINAL
    assert ORIGINAL.endswith(b"\n")  # fixture premise
    assert target.read_bytes().endswith(b"\n")  # final-newline state preserved


def test_delete_last_def_no_final_newline_keeps_module_end(build_indexed_repo):
    repo = build_indexed_repo({TAIL_PATH: TAIL_EDITED})
    assert uses(repo, TAIL_NP, file=TAIL_PATH) == []
    res = preview_delete(repo, TAIL_PATH, TAIL_NP)

    assert res.ok is True, res.error_code
    assert res.new_source == TAIL_ORIGINAL
    assert not res.new_source.endswith(b"\n")  # no-final-newline state kept
    assert res.new_source.splitlines()[-1] == b"end"  # no leading space
    assert _space_only_lines(res.new_source) == []


def test_delete_last_def_final_newline_stays_after_module_end(build_indexed_repo):
    repo = build_indexed_repo({TAIL_PATH: TAIL_EDITED + b"\n"})
    res = preview_delete(repo, TAIL_PATH, TAIL_NP)

    assert res.ok is True, res.error_code
    assert res.new_source == TAIL_ORIGINAL + b"\n"
    assert res.new_source.endswith(b"end\n")  # final newline intact
    assert _space_only_lines(res.new_source) == []


# --- the same rule is language-agnostic: Python guards ------------------------


CLS_PATH = "calc.py"
CLS_TIGHT = (
    b"class Calc:\n"
    b"    def a(self):\n"
    b"        return 1\n"
    b"    def b(self):\n"
    b"        return 2\n"
)


def test_method_delete_between_defs_leaves_no_space_only_line(build_indexed_repo):
    repo = build_indexed_repo({CLS_PATH: CLS_TIGHT})  # no blank separator
    res = preview_delete(repo, CLS_PATH, "Calc/a")

    assert res.ok is True, res.error_code
    assert res.new_source == b"class Calc:\n    def b(self):\n        return 2\n"
    assert _space_only_lines(res.new_source) == []  # def b keeps column 4


def test_method_delete_after_blank_separator_restores_gap(build_indexed_repo):
    repo = build_indexed_repo({
        CLS_PATH: b"class Calc:\n    def a(self):\n        return 1\n\n"
        b"    def b(self):\n        return 2\n"
    })
    res = preview_delete(repo, CLS_PATH, "Calc/b")

    assert res.ok is True, res.error_code
    assert res.new_source == b"class Calc:\n    def a(self):\n        return 1\n"
    assert res.new_source.endswith(b"1\n")  # final-newline state kept


def test_method_delete_crlf_separators_line_aligned(build_indexed_repo):
    repo = build_indexed_repo({
        CLS_PATH: b"class Calc:\r\n    def a(self):\r\n        return 1\r\n\r\n"
        b"    def b(self):\r\n        return 2\r\n"
    })
    res = preview_delete(repo, CLS_PATH, "Calc/b")

    assert res.ok is True, res.error_code
    assert res.new_source == b"class Calc:\r\n    def a(self):\r\n        return 1\r\n"


def test_top_level_column_zero_delete_unchanged(build_indexed_repo):
    """Ordinary (unindented) deletes keep working: same bytes as before."""
    repo = build_indexed_repo({
        "arith.py": b"def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n"
    })
    res = preview_delete(repo, "arith.py", "sub")

    assert res.ok is True, res.error_code
    assert res.new_source == b"def add(a, b):\n    return a + b\n"
