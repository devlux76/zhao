"""Regression (bug 6b773e7, issue #23): field reads are not unresolved refs.

Ground truth from `mix compile` + `mix xref trace` on the reported corpus:
``turn.messages`` (variable), ``&1.kind`` (capture arg) and ``@attr.field``
reads have no parentheses on the right and are map/struct field READS, not
calls — they must not land in the graph as unresolved ``attribute_call``
refs (one file alone produced 17 such diagnostics entries). A bare 0-arity
remote call ``Mod.fun`` (alias on the left) IS a call and must still resolve.
"""

from zhao.graph import _rows
from m3.conftest import assert_resolution_invariants, resolved_refs

SOURCES = {
    "lib/fieldkit/enumer.ex": (
        b"defmodule Fieldkit.Enumer do\n"
        b"  def map(list, fun) do\n"
        b"    fun\n"
        b"  end\n"
        b"end\n"
    ),
    "lib/fieldkit/turn.ex": (
        b"defmodule Fieldkit.Turn do\n"
        b"  def status do\n"
        b"    :ready\n"
        b"  end\n"
        b"end\n"
    ),
    "lib/fieldkit/gate.ex": (
        b"defmodule Fieldkit.Gate do\n"
        b"  alias Fieldkit.Enumer\n"
        b"  alias Fieldkit.Turn\n"
        b"  @defaults %{timeout: 300}\n"
        b"  def check(turn, items) do\n"
        b"    turn.messages\n"
        b"    turn.budget.seen\n"
        b"    @defaults.timeout\n"
        b"    Enumer.map(items, &1.kind)\n"
        b"    Turn.status\n"
        b"  end\n"
        b"end\n"
    ),
}

# the field names that must NEVER reach the graph as refs
FIELD_NAMES = ("messages", "budget", "seen", "timeout", "kind")

CALLERS = {
    # (ref file, ref target, def file, def name_path)
    ("lib/fieldkit/gate.ex", "Enumer__map/2",
     "lib/fieldkit/enumer.ex", "Fieldkit.Enumer/map/2"),
    # bare 0-arity remote call: Mod.fun is still a call
    ("lib/fieldkit/gate.ex", "Turn__status/0",
     "lib/fieldkit/turn.ex", "Fieldkit.Turn/status/0"),
    # the attribute read under @defaults.timeout is visible to rename
    ("lib/fieldkit/gate.ex", "Fieldkit__Gate/@defaults",
     "lib/fieldkit/gate.ex", "Fieldkit.Gate/@defaults"),
}


def test_field_reads_are_not_refs(build_indexed):
    ns = build_indexed(SOURCES, name="ex-field-noise")
    refs = {
        (r[0], r[1], r[2])
        for r in _rows(
            ns.g, "MATCH (r:Ref) RETURN r.file, r.target_name, r.kind"
        )
    }
    noise = {x for x in refs if x[1] in FIELD_NAMES}
    assert not noise, f"field reads emitted as refs: {noise}"
    assert [x for x in refs if x[2] == "attribute_call"] == []


def test_calls_still_resolve_through_field_reads(build_indexed):
    ns = build_indexed(SOURCES, name="ex-field-calls")
    resolved = resolved_refs(ns.g)
    missing = CALLERS - resolved
    assert not missing, f"calls dropped by the field reads: {missing}"
    assert_resolution_invariants(ns.g)
