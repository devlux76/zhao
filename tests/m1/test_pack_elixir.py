"""Elixir pack contract tests — docs/specs/elixir-pack.md (bug f6fc93e).

Red-first: zhao.packs.elixir does not exist yet; collection fails until the
pack lands. Ground truth: fixture bytes mirroring the verified mirai-agent
corpus shapes (nested/two modules per file, multi-clause defp with guards,
grouped aliases, default args, captures, __MODULE__, heredoc traps, module
atoms as values, dynamic dispatch) — never the implementation.
"""

import pytest

from zhao.packs import ExtractedImport, get_pack
from zhao.packs.elixir_resolve import LOCAL_HOP
from m1.elixir_util import APP_EX, HELPER_EX


def _extract(source: bytes):
    pack = get_pack("elixir")
    return pack.extract(pack.parse(source), source)


def _by_name(symbols, name_path):
    return [s for s in symbols if s.name_path == name_path]


# --- symbols -----------------------------------------------------------------


def test_symbols_module_and_functions():
    symbols, _, _ = _extract(HELPER_EX)

    assert {(s.name_path, s.kind) for s in symbols} == {
        ("Helper", "module"),
        ("Helper/@multiplier", "attribute"),
        ("Helper/double/1", "function"),
        ("Helper/apply_twice/2", "function"),
        ("Helper/normalize/1", "functionp"),
        ("Helper/capture_check/0", "function"),
    }


def test_symbols_multiclause_merges_to_one_symbol():
    symbols, _, _ = _extract(HELPER_EX)

    clauses = _by_name(symbols, "Helper/normalize/1")
    assert len(clauses) == 1
    norm = clauses[0]
    # whole span: first clause head through the last clause body
    assert HELPER_EX[norm.start_byte : norm.end_byte] == (
        b"defp normalize(v) when is_integer(v), do: {:ok, v}\n"
        b"  defp normalize(_), do: {:error, :bad}"
    )
    # body offsets stay real bytes (the first clause's body); the merged symbol
    # has no single splice-able body, so its status is ambiguous (bug 914582b)
    assert HELPER_EX[norm.body_start : norm.body_end] == b"{:ok, v}"
    assert norm.body_status == "ambiguous"


def test_symbols_body_ranges():
    symbols, _, _ = _extract(HELPER_EX)

    double = _by_name(symbols, "Helper/double/1")[0]
    assert HELPER_EX[double.start_byte : double.end_byte] == (
        b"def double(x), do: x * @multiplier"
    )
    # one-liner clause: body is the do: pair VALUE expression
    assert HELPER_EX[double.body_start : double.body_end] == b"x * @multiplier"

    check = _by_name(symbols, "Helper/capture_check/0")[0]
    assert HELPER_EX[check.start_byte : check.end_byte] == (
        b"def capture_check, do: &double/1"
    )
    assert HELPER_EX[check.body_start : check.body_end] == b"&double/1"

    mod = _by_name(symbols, "Helper")[0]
    assert HELPER_EX[mod.start_byte : mod.end_byte] == HELPER_EX.rstrip(b"\n")
    assert HELPER_EX[mod.body_start : mod.body_end].startswith(
        b"\n  @multiplier 2\n"
    )
    assert HELPER_EX[mod.body_start : mod.body_end].endswith(b"&double/1\n")


def test_symbols_attribute_metadata_excluded():
    symbols, _, _ = _extract(HELPER_EX)
    nps = {s.name_path for s in symbols}
    # doc/spec metadata attributes are not symbols; value attrs are
    assert "Helper/@doc" not in nps
    assert "Helper/@spec" not in nps
    assert "Helper/@multiplier" in nps
    attr = _by_name(symbols, "Helper/@multiplier")[0]
    assert HELPER_EX[attr.body_start : attr.body_end] == b"2"


def test_symbols_nested_and_two_modules_per_file():
    source = (
        b"defmodule Owner do\n"
        b"  def call(x), do: x\n"
        b"\n"
        b"  defmodule Inner do\n"
        b"    def build(x), do: x\n"
        b"  end\n"
        b"end\n"
        b"\n"
        b"defmodule Other.Tail do\n"
        b"  def zap, do: :ok\n"
        b"end\n"
    )
    symbols, _, _ = _extract(source)
    assert {(s.name_path, s.kind) for s in symbols} == {
        ("Owner", "module"),
        ("Owner/call/1", "function"),
        ("Owner.Inner", "module"),
        ("Owner.Inner/build/1", "function"),
        ("Other.Tail", "module"),
        ("Other.Tail/zap/0", "function"),
    }


def test_symbols_macro_kinds_and_multiline_guard():
    source = (
        b"defmodule M do\n"
        b"  defmacro route(path, opts, do: body), do: :ok\n"
        b"  defmacrop helper(x), do: x\n"
        b"  defp drop(%{\"id\" => id}, ctx)\n"
        b"       when is_integer(id) and is_binary(ctx) do\n"
        b"    {:ok, id}\n"
        b"  end\n"
        b"end\n"
    )
    symbols, _, _ = _extract(source)
    assert {(s.name_path, s.kind) for s in symbols} == {
        ("M", "module"),
        ("M/route/3", "macro"),
        ("M/helper/1", "macrop"),
        ("M/drop/2", "functionp"),
    }
    drop = _by_name(symbols, "M/drop/2")[0]
    # head + guard + body are ONE symbol, never split by the extractor
    assert source[drop.start_byte : drop.end_byte] == (
        b"defp drop(%{\"id\" => id}, ctx)\n"
        b"       when is_integer(id) and is_binary(ctx) do\n"
        b"    {:ok, id}\n"
        b"  end"
    )


# --- refs --------------------------------------------------------------------


def test_refs_local_calls_and_clause_heads():
    _, refs, _ = _extract(HELPER_EX)

    heads = [r for r in refs if r.target_name == "Helper/normalize/1"]
    assert len(heads) == 2  # one ref per clause head: rename covers all clauses
    assert all(r.kind == "call" for r in heads)
    assert {HELPER_EX[r.start_byte : r.end_byte] for r in heads} == {b"normalize"}

    doubles = [r for r in refs if r.target_name == "Helper/double/1"]
    assert len(doubles) == 4  # clause head + two body calls + capture
    assert {r.in_symbol for r in doubles} == {
        "Helper/double/1",
        "Helper/apply_twice/2",
        "Helper/capture_check/0",
    }


def test_refs_qualified_encoding():
    _, refs, _ = _extract(APP_EX)

    by_target = {r.target_name: r for r in refs if r.kind == "call"}
    assert "Helper__double/1" in by_target  # alias-qualified
    assert "Helper__apply_twice/1" in by_target
    assert "App__run/1" in by_target  # fully-qualified (dots encoded away)
    # bug 5f38e6d: stdlib/dep/Erlang remote calls are marked external
    external = {r.target_name for r in refs if r.kind == "external_call"}
    assert {":gen_statem__call/1", "GenServer__start_link/1"} <= external

    qualified = by_target["Helper__double/1"]
    assert APP_EX[qualified.start_byte : qualified.end_byte] == b"Helper.double(x)"
    assert qualified.in_symbol == "App/run/1"


def test_refs_captures():
    _, refs, _ = _extract(HELPER_EX)
    cap = [r for r in refs if r.target_name == "Helper/double/1"
           and HELPER_EX[r.start_byte : r.end_byte] == b"&double/1"]
    assert len(cap) == 1  # &fun/arity capture is a ref

    source = (
        b"defmodule M do\n"
        b"  def f do\n"
        b"    &Mod.fun/2\n"
        b"    & &1\n"
        b"    &var\n"
        b"    fn x -> &other/1 end\n"
        b"  end\n"
        b"end\n"
    )
    _, refs, _ = _extract(source)
    targets = {r.target_name for r in refs if r.kind == "call"}
    # variable captures are not refs; the def head is (clause-head ref);
    # the capture qualifier is a module ref (bug 2504510)
    assert targets == {"M/f/0", "Mod__fun/2", "M/other/1", "mod:Mod"}


def test_refs_attribute_reads():
    _, refs, _ = _extract(HELPER_EX)
    hits = [r for r in refs if r.target_name == "Helper/@multiplier"]
    assert len(hits) == 1
    assert hits[0].kind == "call"
    assert hits[0].in_symbol == "Helper/double/1"
    assert HELPER_EX[hits[0].start_byte : hits[0].end_byte] == b"@multiplier"


def test_refs_module_heredoc_and_string_traps():
    source = (
        b"defmodule M do\n"
        b'  @moduledoc """\n'
        b"  Store.query / Store.write here, `Interoception.sense/0` too.\n"
        b'  """\n'
        b'  @doc "File.read/1 in a doc"\n'
        b"  def f(x), do: x\n"
        b"end\n"
    )
    _, refs, _ = _extract(source)
    # prose Mod.fun in strings/heredocs is never a ref; the def head is
    assert [r.target_name for r in refs] == ["M/f/1"]


def test_refs_module_atoms_as_values_are_not_calls():
    source = (
        b"defmodule M do\n"
        b"  @stable [MiraiRedux.HotLoad, MiraiRedux.Tools]\n"
        b"  def g(ctx), do: Map.get(ctx, :store, MiraiRedux.Store)\n"
        b"end\n"
    )
    _, refs, _ = _extract(source)
    # alias VALUES (list elements, Map.get's 3rd argument) are MODULE refs,
    # never call/arity refs (bug 2504510); the Map.get call and clause head
    # are the only function-level refs
    assert {r.target_name for r in refs} == {
        "M/g/1", "Map__get/3",
        "mod:MiraiRedux__HotLoad", "mod:MiraiRedux__Tools",
        "mod:MiraiRedux__Store", "mod:Map",
    }
    assert not [
        r for r in refs
        if "MiraiRedux" in r.target_name and not r.target_name.startswith("mod:")
    ]


def test_refs_dynamic_dispatch_is_attribute_call():
    _, refs, _ = _extract(APP_EX)
    hits = [r for r in refs if r.kind == "attribute_call"]
    assert len(hits) == 1
    assert hits[0].target_name == "stat"
    assert APP_EX[hits[0].start_byte : hits[0].end_byte] == b"f.stat(x)"

    source = (
        b"defmodule M do\n"
        b"  def h(f), do: f.(1)\n"
        b"end\n"
    )
    _, refs, _ = _extract(source)
    # anonymous fn calls are nameless: only the clause-head ref remains
    assert [r.target_name for r in refs] == ["M/h/1"]


def test_refs_remote_call_followed_by_field_access():
    # bug 557e08d: Mod.f(x).field — the field access is parsed as a call whose
    # dot-target has a CALL on the left. The inner remote call must still be
    # extracted; the trailing .field is map access, not an unresolved ref.
    source = (
        b"defmodule M do\n"
        b"  alias MiraiRedux.Immune\n"
        b"  def gate(message) do\n"
        b"    MiraiRedux.Immune.taste(message).whisper\n"
        b"    Immune.taste(message).whisper\n"
        b"    Mod.f(x).g.h\n"
        b"  end\n"
        b"end\n"
    )
    _, refs, _ = _extract(source)
    calls = {r.target_name for r in refs if r.kind == "call"}
    assert "MiraiRedux__Immune__taste/1" in calls
    assert "Immune__taste/1" in calls
    assert "Mod__f/1" in calls
    # no attribute_call refs: .whisper / .g / .h are field accesses
    assert [r for r in refs if r.kind == "attribute_call"] == []
    # the inner call keeps its OWN span (uses sites must not cover the field)
    hit = [r for r in refs if r.target_name == "MiraiRedux__Immune__taste/1"][0]
    assert source[hit.start_byte : hit.end_byte] == (
        b"MiraiRedux.Immune.taste(message)"
    )
    hit = [r for r in refs if r.target_name == "Mod__f/1"][0]
    assert source[hit.start_byte : hit.end_byte] == b"Mod.f(x)"


def test_refs_pipes_and_do_blocks_count_arity():
    source = (
        b"defmodule M do\n"
        b"  def f(x) do\n"
        b"    x |> Enum.map(&String.upcase/1)\n"
        b"    x |> Kernel.++([\"a\"])\n"
        b"  end\n"
        b"end\n"
    )
    _, refs, _ = _extract(source)
    targets = {r.target_name for r in refs if r.kind == "call"}
    # pipe injects the piped value: map/1 explicit -> map/2; ++/1 -> ++/2;
    # f/1 is the clause head; qualifiers are module refs (bug 2504510).
    # bug 5f38e6d: the stdlib remote calls, the remote capture AND their
    # qualifier module refs are marked external_call (never broken-call noise).
    assert targets == {"M/f/1"}
    external = {r.target_name for r in refs if r.kind == "external_call"}
    assert external == {"Enum__map/2", "Kernel__++/2", "String__upcase/1",
                        "mod:Enum", "mod:String", "mod:Kernel"}

    source = (
        b'defmodule M do\n'
        b'  get "/" do\n'
        b"    :ok\n"
        b"  end\n"
        b"end\n"
    )
    _, refs, _ = _extract(source)
    # do-block sugar is a trailing do: keyword argument: get/1 -> get/2
    assert [r.target_name for r in refs if r.kind == "call"] == ["M/get/2"]


def test_refs_module_ref_for_dunder_module():
    source = (
        b"defmodule M do\n"
        b"  def f(x) do\n"
        b"    GenServer.call(__MODULE__, x)\n"
        b"    %__MODULE__{a: 1}\n"
        b"  end\n"
        b"end\n"
    )
    _, refs, _ = _extract(source)
    hits = [r for r in refs if r.target_name == "__MODULE__"]
    assert len(hits) == 2  # bare argument + struct form
    assert all(r.kind == "call" for r in hits)
    gen = [r for r in refs if r.target_name == "GenServer__call/2"]
    assert len(gen) == 1


# --- imports -----------------------------------------------------------------


def test_imports_alias_expansion_and_directives():
    _, _, imports = _extract(APP_EX)
    assert imports == [
        ExtractedImport(module="Helper", names=[], source_names=[], alias="Helper"),
        ExtractedImport(module="Helper.Sub", names=[], source_names=[], alias="Sub"),
        ExtractedImport(module="Helper.Deeper.Nest", names=[], source_names=[], alias="Nest"),
        ExtractedImport(module="GenServer", names=[], source_names=[], alias=None),
        ExtractedImport(module="Logger", names=[], source_names=[], alias=None),
    ]


def test_imports_behaviour_site():
    source = (
        b"defmodule M do\n"
        b"  @behaviour :gen_statem\n"
        b"  @behaviour WebSock\n"
        b"end\n"
    )
    _, _, imports = _extract(source)
    assert imports == [
        ExtractedImport(module=":gen_statem", names=[], source_names=[], alias=None),
        ExtractedImport(module="WebSock", names=[], source_names=[], alias=None),
    ]


# --- analysis / resolution capabilities --------------------------------------


def test_analyze_uniform_analysis():
    pack = get_pack("elixir")
    a = pack.analyze(pack.parse(HELPER_EX))
    # HELPER_EX has no alias/use sites; every site is a per-call local hop
    assert a.import_sites and all(
        imp.module == "Helper" and imp.names == [imp.source_names[0][len(LOCAL_HOP):]]
        for _, _, imp in a.import_sites
    )
    assert a.exports is None
    b = a.bindings
    # module pseudo-scope + one scope per def clause
    assert len(b.functions) == 6
    # module-private defs surface for the import-hop privacy refusal
    assert "Helper/normalize/1" in b.private
    # declared arities with default parameter positions (1-based)
    assert b.funcs["Helper/apply_twice"] == {2: frozenset({2})}
    assert b.funcs["Helper/double"] == {1: frozenset()}


def test_analyze_import_sites_include_virtual_hops():
    pack = get_pack("elixir")
    a = pack.analyze(pack.parse(APP_EX))
    modules = [imp.module for _, _, imp in a.import_sites]
    assert modules.count("Helper") >= 3  # real alias + per-call virtual sites
    virtual = [
        (sb, eb, imp) for sb, eb, imp in a.import_sites
        if imp.names and imp.names[0].endswith("apply_twice/1")
    ]
    assert len(virtual) == 1
    sb, eb, imp = virtual[0]
    assert APP_EX[sb:eb] == b"Helper.apply_twice(x)"
    assert imp.source_names == ["Helper/apply_twice/1"]


def test_module_candidates_generation():
    # bug 9fae8d0: convention candidates carry BOTH extensions (.ex/.exs per
    # tail, ext innermost) — still fallback-only; the index wins when it has
    # the defmodule (see tests/m3/test_elixir_resolution.py).
    pack = get_pack("elixir")
    assert pack.module_candidates("app.ex", "Helper") == [
        "helper.ex", "helper.exs", "lib/helper.ex", "lib/helper.exs",
        "test/support/helper.ex", "test/support/helper.exs",
    ]
    stems = [
        "lib/demo/executive/context.ex",
        "lib/executive/context.ex",
        "lib/context.ex",
        "demo/executive/context.ex",
        "executive/context.ex",
        "context.ex",
        "test/support/demo/executive/context.ex",
        "test/support/executive/context.ex",
        "test/support/context.ex",
    ]
    assert pack.module_candidates("lib/exec.ex", "Demo.Executive.Context") == [
        candidate for path in stems for candidate in (path, path + "s")
    ]
    assert pack.module_candidates("app.ex", ":gen_statem") == []


def test_map_module_exactly_one_selection():
    pack = get_pack("elixir")
    assert (
        pack.map_module("app.ex", "Helper", lambda c: c == "helper.ex") == "helper.ex"
    )
    assert pack.map_module("app.exs", "Helper", lambda c: c == "helper.exs") == "helper.exs"
    # two present candidates => exactly-one refuses (zero-FP)
    assert (
        pack.map_module("app.ex", "Helper", lambda c: c in ("helper.ex", "lib/helper.ex"))
        is None
    )
    assert pack.map_module("app.ex", "Helper", lambda c: False) is None


def test_target_ids_privacy_and_default_arity():
    from zhao.packs.elixir_resolve import target_ids

    pack = get_pack("elixir")
    analysis = pack.analyze(pack.parse(HELPER_EX))
    ids = {"Helper/normalize/1": 11, "Helper/double/1": 22, "Helper/apply_twice/2": 33}

    def plain_ids(f, n):
        return [ids[n]] if n in ids else []

    def analysis_for(f):
        return analysis

    # defp: a qualified (rule-2) ref can never reach a module-private def
    assert target_ids("helper.ex", "Helper/normalize/1", plain_ids, analysis_for, None) == []
    # exact arity
    assert target_ids("helper.ex", "Helper/double/1", plain_ids, analysis_for, None) == [22]
    # call arity 1 -> declared arity 2 because position 2 has a default
    assert (
        target_ids("helper.ex", "Helper/apply_twice/1", plain_ids, analysis_for, None)
        == [33]
    )
    # no default and no such arity => refuse
    assert (
        target_ids("helper.ex", "Helper/apply_twice/0", plain_ids, analysis_for, None)
        == []
    )


# --- tolerant extraction -----------------------------------------------------


def test_tolerant_on_bad_syntax():
    symbols, refs, imports = _extract(b"defmodule Broken do\n  def broken(:\n")
    assert isinstance(symbols, list)
    assert isinstance(refs, list)
    assert isinstance(imports, list)
