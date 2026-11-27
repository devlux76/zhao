"""Regression (bug 557e08d, issue #21): remote call + trailing field access.

Ground truth from `mix xref trace` on the mirai-agent-redux corpus:
executive.ex:95 calls MiraiRedux.Immune.taste/1 (def taste/2 with a trailing
default) and default_mode.ex:46 calls MiraiRedux.Budget.check/2 — both as
``Mod.f(args).field``. The field access is a map read on the call result: it
is NOT a ref, and it must not hide the inner call from uses/impact.
"""

from zhao.graph import _rows
from m3.conftest import assert_resolution_invariants, resolved_refs

SOURCES = {
    "lib/mirai_redux/immune.ex": (
        b"defmodule MiraiRedux.Immune do\n"
        b"  def taste(message, opts \\\\ []) do\n"
        b"    {message, opts}\n"
        b"  end\n"
        b"end\n"
    ),
    "lib/mirai_redux/executive.ex": (
        b"defmodule MiraiRedux.Executive do\n"
        b"  def gate(message) do\n"
        b"    if MiraiRedux.Immune.taste(message).whisper do\n"
        b"      :ok\n"
        b"    end\n"
        b"  end\n"
        b"end\n"
    ),
    "lib/mirai_redux/budget.ex": (
        b"defmodule MiraiRedux.Budget do\n"
        b"  def check(used, limit) do\n"
        b"    used < limit\n"
        b"  end\n"
        b"end\n"
    ),
    "lib/mirai_redux/default_mode.ex": (
        b"defmodule MiraiRedux.DefaultMode do\n"
        b"  def step(used, limit) do\n"
        b"    unless MiraiRedux.Budget.check(used, limit).exhausted do\n"
        b"      :go\n"
        b"    end\n"
        b"  end\n"
        b"end\n"
    ),
}

# (ref file, ref target, def file, def name_path) — mix xref ground truth
CALLERS = {
    ("lib/mirai_redux/executive.ex", "MiraiRedux__Immune__taste/1",
     "lib/mirai_redux/immune.ex", "MiraiRedux.Immune/taste/2"),
    ("lib/mirai_redux/default_mode.ex", "MiraiRedux__Budget__check/2",
     "lib/mirai_redux/budget.ex", "MiraiRedux.Budget/check/2"),
}


def test_call_followed_by_field_access_resolves(build_indexed):
    ns = build_indexed(SOURCES, name="ex-call-field")
    resolved = resolved_refs(ns.g)
    missing = CALLERS - resolved
    assert not missing, f"callers dropped by the trailing field access: {missing}"
    assert_resolution_invariants(ns.g)


def test_trailing_field_access_is_not_an_unresolved_ref(build_indexed):
    ns = build_indexed(SOURCES, name="ex-call-field-noise")
    unresolved = {
        (r[0], r[1], r[2])
        for r in _rows(
            ns.g,
            "MATCH (r:Ref) WHERE r.resolved = false "
            "RETURN r.file, r.target_name, r.kind",
        )
    }
    noise = {u for u in unresolved if u[1] in ("whisper", "exhausted")}
    assert not noise, f"field accesses reported as unresolved refs: {noise}"
