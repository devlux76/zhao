"""Regression pin (issue #22, bug 5f38e6d): Elixir diagnostics noise.

The dogfood repro indexed a Phoenix-shaped module whose diagnostics listed ~70
unresolved refs; nearly all were language constructs / auto-imported Kernel
names emitted BARE (qualified to the enclosing module: ``Ledger__FollowThrough/
if/2``) or stdlib/dependency REMOTE calls (``DateTime__utc_now/0``,
``Enum__map/2``, ``:gen_statem__call/2``). Acceptance (bug 5f38e6d):

- special forms and Kernel auto-imports are NOT emitted as call refs when the
  enclosing module does not define that name;
- stdlib/dependency remote calls carry kind ``external_call`` and are excluded
  from the unresolved counts (status, diagnostics, index reports);
- diagnostics print target_name in name_path format (dots, not ``__``);
- a misspelled plain-local call IS still reported unresolved.

Fixture names are deliberately neutral (Ledger.*) and the corpus is the M3
hermetic builder (one Ladybug handle per store).
"""

from zhao.graph import _rows, init_schema, open_graph
from zhao.indexer import _index_per_file, _walk_stats, index_repo
from zhao.read import Repo, diagnostics, status
from m1.conftest import _write_proj
from m3.conftest import assert_resolution_invariants, resolved_refs

LEDGER_REL = "lib/ledger/follow_through.ex"

LEDGER_EX = (
    b"defmodule Ledger.FollowThrough do\n"
    b"  def sweep(state, opts) do\n"
    b"    if is_nil(state), do: :ok\n"
    b"    case state do\n"
    b"      nil -> :none\n"
    b"      _ -> :some\n"
    b"    end\n"
    b"    cond do\n"
    b"      is_binary(opts) -> opts\n"
    b"      true -> \"\"\n"
    b"    end\n"
    b"    with {:ok, v} <- read(opts), true <- is_integer(v) do\n"
    b"      v\n"
    b"    end\n"
    b"    try do\n"
    b"      inspect(elem({:a, 1}, 0))\n"
    b"    after\n"
    b"      :ok\n"
    b"    end\n"
    b"    to_string(DateTime.utc_now())\n"
    b"    String.slice(to_string(state), 1, 2)\n"
    b"    Enum.map([state], &trim/1)\n"
    b"    Jason.decode!(\"{}\")\n"
    b"    :gen_statem.call(self(), :ping)\n"
    b"    sheelf(state)\n"
    b"  end\n"
    b"\n"
    b"  defp trim(x), do: x\n"
    b"  defp read(_), do: {:ok, 1}\n"
    b"end\n"
)

# bare calls to language constructs / auto-imported Kernel names: never repo
# symbols unless the module defines the plain name itself
AUTOIMPORTS = (
    "if", "unless", "case", "cond", "with", "try", "receive", "quote",
    "unquote", "super", "for", "when", "to_string", "is_nil", "is_binary",
    "is_integer", "elem", "inspect", "self",
)

# remote calls into Elixir stdlib, Erlang modules and common hex deps; the
# written qualifier of a remote call is ALSO a module ref (bug 2504510) and
# gets the same external marking, so both shapes are listed here.
EXTERNAL_TARGETS = {
    "DateTime__utc_now/0",
    "String__slice/3",
    "Enum__map/2",
    "Jason__decode!/1",
    ":gen_statem__call/2",
    "mod:DateTime",
    "mod:String",
    "mod:Enum",
    "mod:Jason",
}
EXTERNAL_DISPLAY = {
    "DateTime/utc_now/0",
    "String/slice/3",
    "Enum/map/2",
    "Jason/decode!/1",
    ":gen_statem/call/2",
    "DateTime",
    "String",
    "Enum",
    "Jason",
}


def _targets(g, file=LEDGER_REL):
    return {
        r[0]
        for r in _rows(g, "MATCH (r:Ref) WHERE r.file = $f RETURN r.target_name",
                       {"f": file})
    }


def _fn_segment(target: str) -> str:
    """The plain function segment of a ``Mod/name/arity`` or ``Mod__name/arity``."""
    base, _, ar = target.rpartition("/")
    if not ar.isdigit():
        return ""
    return base.rpartition("/")[2]


def test_autoimport_bare_calls_are_not_emitted(build_indexed):
    """if/case/cond/with/try/to_string/is_nil/elem/inspect/is_binary/self are
    language constructs or auto-imported Kernel macros; a module that does not
    define them must not get call refs for them (they can never resolve)."""
    ns = build_indexed({LEDGER_REL: LEDGER_EX}, name="ex-noise-autoimport")
    present = _targets(ns.g)
    offenders = {
        t for t in present
        if _fn_segment(t) in AUTOIMPORTS
    }
    assert not offenders, f"auto-import bare calls emitted as refs: {offenders}"
    assert_resolution_invariants(ns.g)


def test_stdlib_remote_calls_are_external_not_unresolved(build_indexed):
    """Enum/DateTime/String/Jason/:gen_statem remote calls carry kind
    external_call, never resolve, and are excluded from the unresolved list."""
    ns = build_indexed({LEDGER_REL: LEDGER_EX}, name="ex-noise-external")
    rows = {
        r[0]: r[1]
        for r in _rows(
            ns.g,
            "MATCH (r:Ref) WHERE r.file = $f RETURN r.target_name, r.kind, r.resolved",
            {"f": LEDGER_REL},
        )
    }
    missing = EXTERNAL_TARGETS - set(rows)
    assert not missing, f"stdlib remote refs dropped entirely: {missing}"
    wrong = {t: rows[t] for t in EXTERNAL_TARGETS if rows[t] != "external_call"}
    assert not wrong, f"stdlib remote refs not marked external_call: {wrong}"

    unresolved_targets = {
        r[0]
        for r in _rows(
            ns.g,
            "MATCH (r:Ref) WHERE r.file = $f AND r.resolved = false "
            "AND r.kind <> 'external_call' RETURN r.target_name",
            {"f": LEDGER_REL},
        )
    }
    assert not (unresolved_targets & EXTERNAL_TARGETS)
    assert_resolution_invariants(ns.g)


def test_misspelled_plain_local_call_is_still_reported(build_indexed):
    """Zero-FP retention: ``sheelf`` is not an auto-import and not stdlib — a
    broken local call must stay an unresolved ref."""
    ns = build_indexed({LEDGER_REL: LEDGER_EX}, name="ex-noise-misspell")
    rows = _rows(
        ns.g,
        "MATCH (r:Ref) WHERE r.file = $f AND r.target_name = $t "
        "RETURN r.kind, r.resolved",
        {"f": LEDGER_REL, "t": "Ledger__FollowThrough/sheelf/1"},
    )
    assert len(rows) == 1
    assert rows[0][0] == "call" and rows[0][1] is False

    d = diagnostics(Repo(graph=ns.g, root=ns.repo), LEDGER_REL)
    assert "Ledger.FollowThrough/sheelf/1" in {
        rec["target_name"] for rec in d["unresolved"]
    }


def test_status_and_index_report_exclude_external(build_indexed):
    ns = build_indexed({LEDGER_REL: LEDGER_EX}, name="ex-noise-status")
    st = status(Repo(graph=ns.g, root=ns.repo))
    assert st["external"] == len(EXTERNAL_TARGETS)
    unresolved_rows = _rows(
        ns.g,
        "MATCH (r:Ref) WHERE r.resolved = false AND r.kind <> 'external_call' "
        "RETURN count(r)",
    )[0][0]
    assert st["unresolved"] == unresolved_rows
    assert st["unresolved"] + st["external"] + _rows(
        ns.g, "MATCH (r:Ref) WHERE r.resolved = true RETURN count(r)"
    )[0][0] == st["refs"]
    assert ns.report.unresolved == st["unresolved"]  # cold report agrees


def test_diagnostics_reports_name_path_target_names(build_indexed):
    """The stored dot-free encoding (``Ledger__FollowThrough``) is a resolution
    detail; the diagnostics surface prints the name_path form (dots)."""
    ns = build_indexed({LEDGER_REL: LEDGER_EX}, name="ex-noise-display")
    d = diagnostics(Repo(graph=ns.g, root=ns.repo), LEDGER_REL)
    ext = {rec["target_name"] for rec in d["external"]}
    assert ext == EXTERNAL_DISPLAY
    for rec in d["unresolved"] + d["external"]:
        assert "__" not in rec["target_name"] or rec["target_name"] == "__MODULE__", (
            f"dot-free target_name leaked into diagnostics: {rec['target_name']}"
        )


def test_kernel_name_locally_defined_is_kept_and_resolves(build_indexed):
    """A module that defines its own ``to_string/1`` shadows the Kernel
    auto-import: the bare call stays a resolvable ref (zero-FP)."""
    src = (
        b"defmodule Ledger.Shadow do\n"
        b"  def show(x), do: to_string(x)\n"
        b"  def to_string(x), do: \"~\"\n"
        b"end\n"
    )
    ns = build_indexed({"shadow.ex": src}, name="ex-noise-shadow")
    refs = _rows(
        ns.g,
        "MATCH (r:Ref) WHERE r.target_name = 'Ledger__Shadow/to_string/1' "
        "RETURN r.kind, r.resolved",
    )
    assert len(refs) == 2  # clause head + the bare call
    assert all(r[0] == "call" and r[1] is True for r in refs), refs


def test_bulk_and_incremental_agree_on_external_marking(tmp_path):
    """The cold (bulk COPY) and per-file paths store the identical ref state
    including kind external_call, and both report the same unresolved count."""
    tag = "ex-noise-parity"
    repo_b = tmp_path / f"bulk-{tag}"
    _write_proj(repo_b, {LEDGER_REL: LEDGER_EX})
    gb = open_graph(tmp_path / f"bulk-{tag}-store")
    init_schema(gb)
    rb = index_repo(repo_b, gb)

    repo_i = tmp_path / f"inc-{tag}"
    _write_proj(repo_i, {LEDGER_REL: LEDGER_EX})
    gi = open_graph(tmp_path / f"inc-{tag}-store")
    init_schema(gi)
    ri = _index_per_file(repo_i, gi, _walk_stats(repo_i), {})

    def ref_state(g):
        return sorted(
            (r[0], r[1], r[2], bool(r[3]))
            for r in _rows(
                g,
                "MATCH (r:Ref) RETURN r.file, r.target_name, r.kind, r.resolved",
            )
        )

    assert ref_state(gb) == ref_state(gi)
    assert resolved_refs(gb) == resolved_refs(gi)
    assert rb.unresolved == ri.unresolved
    assert status(Repo(graph=gb, root=repo_b)) == status(Repo(graph=gi, root=repo_i))
