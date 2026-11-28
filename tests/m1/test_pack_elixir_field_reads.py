"""Elixir field reads vs. dispatch — regression for bug 6b773e7 (issue #23).

Ground truth from `mix compile` + `mix xref trace`: `var.field`, `&N.field`
and `@attr.field` with no parentheses are map/struct ACCESS, not calls; the
pack must not emit refs for them (they used to surface as dozens of
unresolved ``attribute_call`` diagnostics per file). A bare 0-arity
``Mod.fun`` on an alias IS a call and stays reported; parenthesized
receiver-var dispatch stays ``attribute_call``. Companion of the graph test
``tests/m3/test_elixir_field_access_noise.py``.
"""

from zhao.packs import get_pack


def _extract(source: bytes):
    pack = get_pack("elixir")
    return pack.extract(pack.parse(source), source)


def test_refs_struct_map_field_reads_are_not_refs():
    # bug 6b773e7: `turn.messages` / `&1.kind` / `@attr.field` with no call
    # syntax are map/struct READS (mix xref trace lists no call for them):
    # no ref. Only parenthesized/do dispatch is reported; a bare 0-arity
    # `Mod.fun` on an alias is a call and must stay visible.
    source = (
        b"defmodule M do\n"
        b"  @defaults %{timeout: 300}\n"
        b"  def gate(turn, items) do\n"
        b"    turn.messages\n"
        b"    turn.budget.seen\n"
        b"    @defaults.timeout\n"
        b"    Enum.map(items, &1.kind)\n"
        b"    Mod.fun\n"
        b"    var.cb(1)\n"
        b"    cb.(1)\n"
        b"  end\n"
        b"end\n"
    )
    _, refs, _ = _extract(source)
    # `mod:Enum` / `mod:Mod` are the qualifier module refs (coexisting
    # rename-coverage behavior, not field reads)
    assert {(r.kind, r.target_name) for r in refs} == {
        ("call", "M/gate/2"),        # clause head
        ("call", "M/@defaults"),     # the attribute read under `@defaults.timeout`
        ("external_call", "Enum__map/2"),  # aliased/qualified stdlib call (#22)
        ("external_call", "mod:Enum"),     # qualifier module ref (rename coverage)
        ("call", "Mod__fun/0"),      # bare zero-arity remote call: still a call
        ("call", "mod:Mod"),         # qualifier module ref (rename coverage)
        ("attribute_call", "cb"),    # var.cb(1): dynamic dispatch WITH args
    }
    # no ref may cover a field-read expression
    spans = {source[r.start_byte : r.end_byte] for r in refs}
    for expr in (b"turn.messages", b"turn.budget", b"turn.budget.seen",
                 b"seen", b"@defaults.timeout", b"&1.kind", b"cb.(1)"):
        assert expr not in spans


def test_refs_parenthesized_zero_arity_dispatch_stays_attribute_call():
    # `turn.messages()` has call syntax: a dispatch attempt, reported as
    # before (bug 6b773e7 is only about the NO-parentheses shape)
    source = (
        b"defmodule M do\n"
        b"  def g(turn), do: turn.messages()\n"
        b"end\n"
    )
    _, refs, _ = _extract(source)
    assert [(r.kind, r.target_name) for r in refs] == [
        ("call", "M/g/1"),
        ("attribute_call", "messages"),
    ]


def test_refs_call_result_field_chain_still_not_a_ref():
    # 557e08d companion: the call-left branch already skipped `.field`;
    # `f(x).g.h(...)` (dispatch after a field read) must stay attribute_call.
    source = (
        b"defmodule M do\n"
        b"  def gate(x) do\n"
        b"    load(x).field\n"
        b"    load(x).field(1)\n"
        b"  end\n"
        b"end\n"
    )
    _, refs, _ = _extract(source)
    fields = [r for r in refs if r.kind == "attribute_call"]
    assert [(r.target_name, source[r.start_byte : r.end_byte]) for r in fields] == [
        ("field", b"load(x).field(1)"),
    ]
    assert [r.target_name for r in refs if r.kind == "call"] == [
        "M/gate/1", "M/load/1", "M/load/1",
    ]
