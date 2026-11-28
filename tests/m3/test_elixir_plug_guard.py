"""Plug callbacks and router route blocks are real uses/symbols (bug 461bea1).

A module using ``Plug.Builder``/``Plug.Router`` compiles ``plug :guard`` into a
local ``guard(conn, opts)`` call, so the atom names a same-module function.
``Plug.Router`` route macros (``get "/x" do ... end`` and the one-line
``do:`` form) are not symbols: each becomes a ``route VERB path`` symbol that
owns the refs in its body, with the exact editable body range of a clause.

Ground truth is the fixture bytes plus Plug 1.20.4/Elixir semantics, never the
implementation. The fixture is redux-SHAPED but contains no private code.
"""

import gc

from m2.conftest import _write_proj, build_indexed_repo  # noqa: F401 (fixture)
from zhao.graph import _rows, open_graph
from zhao.read import outline, uses
from zhao.rename import preview_rename
from zhao.state import repo_store_dir
from zhao.stamp import ELIXIR_EXTRACT_STAMP, invalidate_stale_elixir
from zhao.write import apply_replace_body, preview_delete, preview_replace_body

GW_EX = (
    b"defmodule Gw do\n"
    b"  use Plug.Router\n"
    b"  plug(:host_guard)\n"
    b"  plug :log_req, []\n"
    b"  get \"/say\" do\n"
    b"    Life.say(conn)\n"
    b"  end\n"
    b"  get \"/one\", assigns: %{flag: true}, do: Life.say(conn)\n"
    b"  match _ do\n"
    b"    send_resp(conn, 404, \"\")\n"
    b"  end\n"
    b"  def get(conn, _opts), do: conn\n"
    b"  defp host_guard(conn, _opts), do: conn\n"
    b"  defp log_req(conn, _opts), do: conn\n"
    b"end\n"
)
LIFE_EX = b"defmodule Life do\n  def say(conn), do: conn\nend\n"
SOURCES = {"gw.ex": GW_EX, "life.ex": LIFE_EX}

SAY = "Gw/route GET %2Fsay"
ONE = "Gw/route GET %2Fone"
MATCH = "Gw/route MATCH _"


def _route(repo, name_path):
    [sym] = [s for s in outline(repo, "gw.ex") if s["name_path"] == name_path]
    return sym


def test_both_plug_atom_spellings_are_uses_of_the_same_module_callback(
    build_indexed_repo,
):
    repo = build_indexed_repo(SOURCES, name="plug-atoms")

    for guard, atom in (("host_guard", b":host_guard"), ("log_req", b":log_req")):
        hits = uses(repo, f"Gw/{guard}/2")
        assert [(GW_EX[h["start_byte"] : h["end_byte"]], h["in_symbol"]) for h in hits] == [
            (atom, "Gw")
        ]


def test_static_quoted_atom_spellings_are_uses_too(build_indexed_repo):
    source = (
        b"defmodule Quoted do\n"
        b"  use Plug.Router\n"
        b'  plug(:"host_guard")\n'
        b'  plug :"log_req", []\n'
        b"  defp host_guard(conn, _opts), do: conn\n"
        b"  defp log_req(conn, _opts), do: conn\n"
        b"end\n"
    )
    repo = build_indexed_repo({"quoted.ex": source}, name="plug-quoted-atoms")

    for guard, atom in (("host_guard", b':"host_guard"'), ("log_req", b':"log_req"')):
        hits = uses(repo, f"Quoted/{guard}/2")
        assert [(source[h["start_byte"] : h["end_byte"]], h["in_symbol"]) for h in hits] == [
            (atom, "Quoted")
        ]
        assert preview_delete(repo, "quoted.ex", f"Quoted/{guard}/2").error_code == (
            "has_callers"
        )


def test_delete_refuses_with_only_the_real_atom_caller_no_self_head(
    build_indexed_repo,
):
    repo = build_indexed_repo(SOURCES, name="plug-delete")
    pre = (repo.root / "gw.ex").read_bytes()

    for guard, atom in (("host_guard", b":host_guard"), ("log_req", b":log_req")):
        p = preview_delete(repo, "gw.ex", f"Gw/{guard}/2")
        assert p.ok is False
        assert p.error_code == "has_callers"
        # Exactly the atom site: the def clause head is not a caller (#43).
        assert [(c["in_symbol"], GW_EX[c["start_byte"] : c["end_byte"]])
                for c in p.callers] == [("Gw", atom)]
    assert (repo.root / "gw.ex").read_bytes() == pre


def test_strict_rename_of_a_plug_callback_refuses_conservatively(
    build_indexed_repo,
):
    repo = build_indexed_repo(SOURCES, name="plug-rename")
    atom_at = GW_EX.index(b"host_guard")  # the atom's name bytes, not the colon

    p = preview_rename(repo, "gw.ex", "Gw/host_guard/2", "safe_guard")

    assert p.ok is False
    assert p.error_code == "scope_uncertain"
    [uncertain] = [u for u in p.uncertainty if u["start_byte"] == atom_at]
    assert uncertain["reason"] == "unresolved_occurrence"
    assert (repo.root / "gw.ex").read_bytes() == GW_EX


def test_route_symbols_get_the_exact_body_of_block_and_one_line_forms(
    build_indexed_repo,
):
    repo = build_indexed_repo(SOURCES, name="route-symbols")

    routes = {s["name_path"]: s for s in outline(repo, "gw.ex") if s["kind"] == "route"}
    assert set(routes) == {SAY, ONE, MATCH}
    assert {
        np: (GW_EX[s["body_start"] : s["body_end"]], s["body_status"])
        for np, s in routes.items()
    } == {
        SAY: (b"Life.say(conn)", "ok"),
        ONE: (b"Life.say(conn)", "ok"),
        MATCH: (b'send_resp(conn, 404, "")', "ok"),
    }
    # A route is not a function: its macro call is not a use of local get/2.
    assert uses(repo, "Gw/get/2") == []


def test_route_bodies_own_their_refs_not_the_whole_module(build_indexed_repo):
    repo = build_indexed_repo(SOURCES, name="route-refs")

    say = {
        (GW_EX[h["start_byte"] : h["end_byte"]], h["in_symbol"])
        for h in uses(repo, "Life/say/1")
        if h["file"] == "gw.ex"
    }
    assert say == {
        (b"Life.say(conn)", SAY),
        (b"Life.say(conn)", ONE),
    }


def test_replace_block_route_body_preserves_do_end_and_neighbours(
    build_indexed_repo,
):
    repo = build_indexed_repo(SOURCES, name="route-block-edit")
    route = _route(repo, SAY)
    start, end = route["body_start"], route["body_end"]
    assert GW_EX[start:end] == b"Life.say(conn)"
    new_body = 'send_resp(conn, 200, "")'
    expected = GW_EX[:start] + new_body.encode() + GW_EX[end:]

    res = apply_replace_body(repo, "gw.ex", SAY, new_body)

    assert res.applied is True, res.error_code
    assert (repo.root / "gw.ex").read_bytes() == expected
    assert b"get \"/say\" do\n    send_resp(conn, 200, \"\")\n  end" in expected
    assert b'get "/one", assigns: %{flag: true}, do: Life.say(conn)' in expected
    assert b'match _ do\n    send_resp(conn, 404, "")' in expected


def test_replace_one_line_route_body_keeps_options_before_do(build_indexed_repo):
    repo = build_indexed_repo(SOURCES, name="route-one-line-edit")
    route = _route(repo, ONE)
    start, end = route["body_start"], route["body_end"]
    assert GW_EX[start:end] == b"Life.say(conn)"
    expected = GW_EX[:start] + b":ok" + GW_EX[end:]

    res = apply_replace_body(repo, "gw.ex", ONE, ":ok")

    assert res.applied is True, res.error_code
    assert (repo.root / "gw.ex").read_bytes() == expected
    assert b'get "/one", assigns: %{flag: true}, do: :ok' in expected
    # Only the one-line do value changed; the block route's body is untouched.
    assert expected.count(b"Life.say(conn)") == 1


def test_duplicate_method_and_path_stay_ambiguous_on_edits(build_indexed_repo):
    source = (
        b"defmodule Dup do\n"
        b"  use Plug.Router\n"
        b"  get \"/same\" do\n"
        b"    :one\n"
        b"  end\n"
        b"  get \"/same\" do\n"
        b"    :two\n"
        b"  end\n"
        b"end\n"
    )
    repo = build_indexed_repo({"dup.ex": source}, name="route-duplicate")
    np = "Dup/route GET %2Fsame"
    assert len([s for s in outline(repo, "dup.ex") if s["name_path"] == np]) == 2

    edit = preview_replace_body(repo, "dup.ex", np, ":three")
    rename = preview_rename(repo, "dup.ex", np, "renamed")

    assert (edit.ok, edit.error_code) == (False, "ambiguous_target")
    assert (rename.ok, rename.error_code) == (False, "ambiguous_target")
    assert (repo.root / "dup.ex").read_bytes() == source


def test_route_rename_is_refused_and_touches_nothing(build_indexed_repo):
    repo = build_indexed_repo(SOURCES, name="route-rename")

    p = preview_rename(repo, "gw.ex", SAY, "renamed")

    assert p.ok is False
    assert p.error_code == "unknown_target"
    assert (repo.root / "gw.ex").read_bytes() == GW_EX


def test_plug_builder_gets_callbacks_but_not_route_symbols(build_indexed_repo):
    source = (
        b"defmodule BuilderOnly do\n"
        b"  use Plug.Builder\n"
        b"  plug :guard\n"
        b"  get \"/not-a-route\" do\n"
        b"    :ignored\n"
        b"  end\n"
        b"  defp guard(conn, _opts), do: conn\n"
        b"end\n"
    )
    repo = build_indexed_repo({"builder.ex": source}, name="builder-only")

    assert [s for s in outline(repo, "builder.ex") if s["kind"] == "route"] == []
    hits = uses(repo, "BuilderOnly/guard/2")
    assert [(source[h["start_byte"] : h["end_byte"]], h["in_symbol"]) for h in hits] == [
        (b":guard", "BuilderOnly")
    ]
    assert preview_delete(repo, "builder.ex", "BuilderOnly/guard/2").error_code == (
        "has_callers"
    )


def test_extraction_stamp_migrates_the_pre_plug_store(build_indexed_repo):
    repo = build_indexed_repo({"gw.ex": SOURCES["gw.ex"]}, name="stamp")
    g = repo.graph
    assert ELIXIR_EXTRACT_STAMP == "7"
    g.conn.execute(
        "MATCH (m:Meta {k: 'elixir_extract'}) SET m.v = '6'"
    )
    [sha] = _rows(g, "MATCH (f:File) WHERE f.lang = 'elixir' RETURN f.sha256")[0]

    invalidate_stale_elixir(g)

    assert _rows(g, "MATCH (m:Meta {k: 'elixir_extract'}) RETURN m.v") == [["7"]]
    assert _rows(g, "MATCH (f:File) WHERE f.lang = 'elixir' RETURN f.sha256") == [[""]]


def test_nested_module_symbols_survive_and_keep_their_own_route_refs(
    build_indexed_repo,
):
    source = (
        b"defmodule Outer do\n"
        b"  use Plug.Router\n"
        b"  get \"/outer\" do\n"
        b"    Life.say(conn)\n"
        b"  end\n"
        b"  defmodule Inner do\n"
        b"    use Plug.Router\n"
        b"    get \"/inner\" do\n"
        b"      Life.say(conn)\n"
        b"    end\n"
        b"  end\n"
        b"end\n"
    )
    repo = build_indexed_repo({"outer.ex": source, "life.ex": LIFE_EX}, name="nested")

    nps = {s["name_path"] for s in outline(repo, "outer.ex")}
    assert {"Outer", "Outer/route GET %2Fouter", "Outer.Inner",
            "Outer.Inner/route GET %2Finner"} <= nps
    owners = {
        (source[h["start_byte"] : h["end_byte"]], h["in_symbol"])
        for h in uses(repo, "Life/say/1")
        if h["file"] == "outer.ex"
    }
    assert owners == {
        (b"Life.say(conn)", "Outer/route GET %2Fouter"),
        (b"Life.say(conn)", "Outer.Inner/route GET %2Finner"),
    }