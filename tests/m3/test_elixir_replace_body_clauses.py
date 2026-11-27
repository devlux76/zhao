"""Bug 13f5453 (issue #16): a multi-clause function has no single body, so
replace_body must refuse instead of rewriting its siblings.

Shape is the reported repro: three `pace/1` clauses written as single-line
`do:` pairs, plus a sibling `defp` group and a one-clause function in the same
file. The extraction merges the group into ONE symbol (inspect/outline report a
single address for all three clauses), so a body edit cannot name one clause:
before the fix landed on main the preview answered ok:true and produced
`def pace(%{state: :rested}), do: 2.5` alone, deleting the other two branches
([2.5, :no_clause, :no_clause] with a FunctionClauseError instead of the
ground-truth [1.0, 2.5, 4.0]). That ground truth needs the BEAM, so this hermetic
suite pins the safe half of the contract: the group is marked
`body_status="ambiguous"`, preview and apply both refuse with
`ambiguous_target`, and every byte of the file stays put. Addressing one clause
is the tracked follow-up; the gate lives on the STATUS, never on the offsets
(packs/elixir.py keeps the first clause's offsets as real bytes).

Independent of bug 914582b's multiline do-block whitespace work: no do/end body
appears here.
"""

import pytest

from m2.conftest import build_indexed_repo  # noqa: F401 (imported fixture)
from zhao.read import inspect_symbol, outline
from zhao.write import apply_replace_body, file_revision, preview_replace_body

PATH = "lib/body_redux/interoception.ex"
MOD = "BodyRedux.Interoception"
PACE = f"{MOD}/pace/1"
FELT = f"{MOD}/felt/2"
STRIDE = f"{MOD}/stride/1"
CODE = "2.5"

CLAUSE_RESTED = b"  def pace(%{state: :rested}), do: 1.0\n"
CLAUSE_STRAINING = b"  def pace(%{state: :straining}), do: 2.0\n"
CLAUSE_OVERWORKED = b"  def pace(%{state: :overworked}), do: 4.0\n"

SOURCE = (
    b"defmodule BodyRedux.Interoception do\n"
    b"  def stride(%{state: s}), do: felt(s, 1)\n"
    b"\n"
    b'  @doc "Breath length multiplier from the body\'s state."\n'
    + CLAUSE_RESTED
    + CLAUSE_STRAINING
    + CLAUSE_OVERWORKED
    + b"\n"
    b'  defp felt(:rested, _), do: "warm and rested"\n'
    b'  defp felt(:straining, _), do: "easing my pace"\n'
    b'  defp felt(:overworked, _), do: "slowing down"\n'
    b"end\n"
)


@pytest.fixture
def ex_repo(build_indexed_repo):
    return build_indexed_repo({PATH: SOURCE}, name="clauses")


def _only_symbol(repo, name_path):
    """The single record the index reports for name_path (the repro's premise)."""
    records = [s for s in outline(repo, PATH) if s["name_path"] == name_path]
    assert len(records) == 1, [s["name_path"] for s in records]
    return records[0]


def test_clause_group_is_one_address_marked_ambiguous(ex_repo):
    """inspect/outline report ONE symbol covering all three clauses, and its
    body_status — not its offsets — is what refuses the write."""
    sym = _only_symbol(ex_repo, PACE)
    span = SOURCE[sym["start_byte"] : sym["end_byte"]]

    assert sym["body_status"] == "ambiguous"
    assert span.count(b"def pace(") == 3, "the one address spans its siblings"
    assert SOURCE[sym["body_start"] : sym["body_end"]] == b"1.0", (
        "the stored body is only the first clause: splicing it could not reach"
        " the clauses the caller meant to keep"
    )
    assert inspect_symbol(ex_repo, PACE, PATH)["body_status"] == "ambiguous"


def test_preview_three_do_colon_clauses_refuses_ambiguous_target(ex_repo):
    """The reported call, revision pin included: refuse, never ok:true."""
    revision = file_revision(ex_repo, PATH)
    sym = _only_symbol(ex_repo, PACE)
    preview = preview_replace_body(ex_repo, PATH, PACE, CODE, revision)

    assert preview.ok is False
    assert preview.error_code == "ambiguous_target"
    assert preview.new_source == SOURCE
    assert preview.diff == ""
    assert preview.bytes_changed == 0
    assert preview.candidates == [
        {"path": PATH, "name_path": PACE, "range": [sym["start_byte"], sym["end_byte"]]}
    ]


def test_apply_three_do_colon_clauses_leaves_the_file_untouched(ex_repo):
    target = ex_repo.root / PATH
    revision = file_revision(ex_repo, PATH)

    result = apply_replace_body(ex_repo, PATH, PACE, CODE, revision)

    assert result.applied is False
    assert result.error_code == "ambiguous_target"
    assert target.read_bytes() == SOURCE


@pytest.mark.parametrize(
    ("name_path", "first_body"),
    [(PACE, b"1.0"), (FELT, b'"warm and rested"')],
)
def test_every_multi_clause_group_refuses(build_indexed_repo, name_path, first_body):
    """def and defp groups behave alike: one ambiguous record, one refusal."""
    repo = build_indexed_repo({PATH: SOURCE}, name="groups")
    sym = _only_symbol(repo, name_path)
    preview = preview_replace_body(repo, PATH, name_path, CODE)

    assert sym["body_status"] == "ambiguous"
    assert SOURCE[sym["body_start"] : sym["body_end"]] == first_body
    assert (preview.ok, preview.error_code) == (False, "ambiguous_target")
    assert preview.new_source == SOURCE


def test_single_clause_sibling_still_previews_ok(ex_repo):
    """The gate is per symbol: a one-clause function in the same file, whose
    body the caller really does address, must still be editable."""
    preview = preview_replace_body(ex_repo, PATH, STRIDE, "felt(s, 2)")

    assert preview.ok is True, preview.validation.errors
    assert preview.new_source == SOURCE.replace(b"felt(s, 1)", b"felt(s, 2)")
