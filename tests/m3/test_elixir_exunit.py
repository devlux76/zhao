"""Issue #43 (ExUnit attribution half): test blocks own their body refs.

Before this pass every call in ``test "..." do ... end`` was attributed to the
enclosing module (``ShopTest``), so ``impact`` could not say which test
exercises a function. A module that explicitly ``use``s ``ExUnit.Case`` now
gets ``test`` symbols (describe-qualified) whose exact body ranges own those
refs; static block and one-line ``do:`` forms both work, dynamic names and
non-ExUnit modules stay untouched, and nested owners keep their refs.

Ground truth is the fixture bytes plus ExUnit 1.20.4 semantics, never the
implementation. The fixture is synthetic and contains no private code.
"""

from m2.conftest import build_indexed_repo  # noqa: F401 (fixture)
from zhao.graph import _rows
from zhao.read import outline, uses
from zhao.rename import preview_rename
from zhao.stamp import ELIXIR_EXTRACT_STAMP, invalidate_stale_elixir
from zhao.write import preview_delete, preview_replace_body

CART_EX = b"defmodule Cart do\n  def buy(item), do: item\nend\n"
PAY_EX = b"defmodule Payments do\n  def charge(n), do: n\nend\n"

SHOP_EX = (
    b"defmodule ShopTest do\n"
    b"  use ExUnit.Case, async: true\n"
    b"  @tag :slow\n"
    b"  setup do\n"
    b"    {:ok, thing: prepare()}\n"
    b"  end\n"
    b'  test "buys item" do\n'
    b"    Cart.buy(:item)\n"
    b"  end\n"
    b'  test "pays", do: Payments.charge(42)\n'
    b'  describe "checkout" do\n'
    b'    test "applies coupon" do\n'
    b"      Cart.buy(:coupon)\n"
    b"    end\n"
    b'    test "calls helper" do\n'
    b"      helper()\n"
    b"    end\n"
    b"  end\n"
    b"  defp helper, do: :ok\n"
    b"  defp prepare, do: :ok\n"
    b"end\n"
)

BUYS = "ShopTest/test buys item"
PAYS = "ShopTest/test pays"
COUPON = "ShopTest/describe checkout/test applies coupon"
HELPER = "ShopTest/describe checkout/test calls helper"

SOURCES = {
    "cart.ex": CART_EX,
    "payments.ex": PAY_EX,
    "shop_test.exs": SHOP_EX,
}


def _tests(repo, path="shop_test.exs"):
    return {s["name_path"]: s for s in outline(repo, path) if s["kind"] == "test"}


def test_static_tests_are_symbols_with_exact_block_and_do_bodies(
    build_indexed_repo,
):
    repo = build_indexed_repo(SOURCES, name="exunit-symbols")
    tests = _tests(repo)

    assert set(tests) == {BUYS, PAYS, COUPON, HELPER}
    assert {
        np: (SHOP_EX[s["body_start"]:s["body_end"]], s["body_status"])
        for np, s in tests.items()
    } == {
        BUYS: (b"Cart.buy(:item)", "ok"),
        PAYS: (b"Payments.charge(42)", "ok"),
        COUPON: (b"Cart.buy(:coupon)", "ok"),
        HELPER: (b"helper()", "ok"),
    }
    # The symbol span is the whole test call; the body is the inner statements.
    buys = tests[BUYS]
    assert SHOP_EX[buys["start_byte"]:buys["end_byte"]] == (
        b'test "buys item" do\n    Cart.buy(:item)\n  end'
    )
    pays = tests[PAYS]
    assert SHOP_EX[pays["start_byte"]:pays["end_byte"]] == (
        b'test "pays", do: Payments.charge(42)'
    )


def test_qualified_and_bare_calls_belong_to_their_tests(build_indexed_repo):
    repo = build_indexed_repo(SOURCES, name="exunit-refs")

    cart = {
        (SHOP_EX[h["start_byte"]:h["end_byte"]], h["in_symbol"])
        for h in uses(repo, "Cart/buy/1")
        if h["file"] == "shop_test.exs"
    }
    assert cart == {
        (b"Cart.buy(:item)", BUYS),
        (b"Cart.buy(:coupon)", COUPON),
    }
    assert [
        (SHOP_EX[h["start_byte"]:h["end_byte"]], h["in_symbol"])
        for h in uses(repo, "Payments/charge/1")
        if h["file"] == "shop_test.exs"
    ] == [(b"Payments.charge(42)", PAYS)]
    # A bare same-module call resolves (rule 1) and moves with its test.
    assert [
        (SHOP_EX[h["start_byte"]:h["end_byte"]], h["in_symbol"])
        for h in uses(repo, "ShopTest/helper/0")
    ] == [(b"helper()", HELPER)]


def test_describe_separates_identical_test_names(build_indexed_repo):
    source = (
        b"defmodule SplitTest do\n"
        b"  use ExUnit.Case\n"
        b'  describe "left" do\n'
        b'    test "same" do\n'
        b"      Cart.buy(:left)\n"
        b"    end\n"
        b"  end\n"
        b'  describe "right" do\n'
        b'    test "same" do\n'
        b"      Payments.charge(:right)\n"
        b"    end\n"
        b"  end\n"
        b"end\n"
    )
    repo = build_indexed_repo({"split_test.exs": source, "cart.ex": CART_EX,
                               "payments.ex": PAY_EX}, name="exunit-describes")

    left = "SplitTest/describe left/test same"
    right = "SplitTest/describe right/test same"
    assert set(_tests(repo, "split_test.exs")) == {left, right}
    left_hits = uses(repo, "Cart/buy/1")
    right_hits = uses(repo, "Payments/charge/1")
    assert [(source[h["start_byte"]:h["end_byte"]], h["in_symbol"]) for h in left_hits
            if h["file"] == "split_test.exs"] == [(b"Cart.buy(:left)", left)]
    assert [(source[h["start_byte"]:h["end_byte"]], h["in_symbol"]) for h in right_hits
            if h["file"] == "split_test.exs"] == [(b"Payments.charge(:right)", right)]


def test_test_macro_call_is_not_a_use_of_test_2(build_indexed_repo):
    repo = build_indexed_repo(SOURCES, name="exunit-macro-ref")
    assert uses(repo, "ShopTest/test/2") == []


def test_setup_tag_and_module_level_calls_keep_the_module_owner(
    build_indexed_repo,
):
    repo = build_indexed_repo(SOURCES, name="exunit-surroundings")

    assert [
        (SHOP_EX[h["start_byte"]:h["end_byte"]], h["in_symbol"])
        for h in uses(repo, "ShopTest/prepare/0")
    ] == [(b"prepare()", "ShopTest")]
    # @tag stays an attribute symbol; setup is not a test symbol.
    assert [s["name_path"] for s in outline(repo, "shop_test.exs")
            if s["kind"] == "attribute"] == ["ShopTest/@tag"]
    assert not any(s["name_path"].endswith("/setup") for s in outline(repo, "shop_test.exs"))


def test_non_exunit_and_custom_case_modules_are_untouched(build_indexed_repo):
    source = (
        b"defmodule PlainTest do\n"
        b'  test "not exunit" do\n'
        b"    Cart.buy(:plain)\n"
        b"  end\n"
        b"end\n"
        b"defmodule CustomTest do\n"
        b"  use MyCase\n"
        b'  test "custom" do\n'
        b"    Cart.buy(:custom)\n"
        b"  end\n"
        b"end\n"
    )
    repo = build_indexed_repo({"plain_test.exs": source, "cart.ex": CART_EX},
                              name="exunit-non-exunit")

    assert _tests(repo, "plain_test.exs") == {}
    assert {h["in_symbol"] for h in uses(repo, "Cart/buy/1")} == {
        "PlainTest", "CustomTest",
    }


def test_dynamic_names_and_dynamic_describes_are_not_indexed(build_indexed_repo):
    source = (
        b"defmodule DynTest do\n"
        b"  use ExUnit.Case\n"
        b'  test "prefix #{name}" do\n'
        b"    Cart.buy(:interpolated)\n"
        b"  end\n"
        b"  test name do\n"
        b"    Cart.buy(:variable)\n"
        b"  end\n"
        b'  test "escaped\\nname" do\n'
        b"    Cart.buy(:escaped)\n"
        b"  end\n"
        b'  describe "dyn #{scope}" do\n'
        b'    test "inside" do\n'
        b"      Cart.buy(:dynamic_describe)\n"
        b"    end\n"
        b"  end\n"
        b"end\n"
    )
    repo = build_indexed_repo({"dyn_test.exs": source, "cart.ex": CART_EX},
                              name="exunit-dynamic")

    assert _tests(repo, "dyn_test.exs") == {}
    assert {h["in_symbol"] for h in uses(repo, "Cart/buy/1")} == {"DynTest"}


def test_invalid_nested_describes_are_left_alone(build_indexed_repo):
    # ExUnit 1.20.4 raises at compile time on a describe inside a describe;
    # only the valid single level is indexed and the nested subtree is inert.
    source = (
        b"defmodule BadNestTest do\n"
        b"  use ExUnit.Case\n"
        b'  describe "outer" do\n'
        b'    test "kept" do\n'
        b"      Cart.buy(:kept)\n"
        b"    end\n"
        b'    describe "inner" do\n'
        b'      test "ignored" do\n'
        b"        Cart.buy(:ignored)\n"
        b"      end\n"
        b"    end\n"
        b"  end\n"
        b"end\n"
    )
    repo = build_indexed_repo({"bad_nest_test.exs": source, "cart.ex": CART_EX},
                              name="exunit-bad-nest")

    assert set(_tests(repo, "bad_nest_test.exs")) == {
        "BadNestTest/describe outer/test kept"
    }
    assert {
        (source[h["start_byte"]:h["end_byte"]], h["in_symbol"])
        for h in uses(repo, "Cart/buy/1")
        if h["file"] == "bad_nest_test.exs"
    } == {
        (b"Cart.buy(:kept)", "BadNestTest/describe outer/test kept"),
        (b"Cart.buy(:ignored)", "BadNestTest"),
    }


def test_nested_definitions_keep_their_own_owners(build_indexed_repo):
    source = (
        b"defmodule Outer do\n"
        b"  def call, do: :ok\n"
        b"end\n"
        b"defmodule WrapperTest do\n"
        b"  use ExUnit.Case\n"
        b'  test "wraps" do\n'
        b"    defmodule Inner do\n"
        b"      def go, do: Outer.call()\n"
        b"    end\n"
        b"    WrapperTest.helper()\n"
        b"  end\n"
        b"  def helper, do: :ok\n"
        b"end\n"
    )
    repo = build_indexed_repo({"wrapper_test.exs": source}, name="exunit-nested")

    assert "WrapperTest.Inner/go/0" in {
        s["name_path"] for s in outline(repo, "wrapper_test.exs")
    }
    assert [
        h["in_symbol"]
        for h in uses(repo, "Outer/call/0")
    ] == ["WrapperTest.Inner/go/0"]
    assert [
        h["in_symbol"]
        for h in uses(repo, "WrapperTest/helper/0")
    ] == ["WrapperTest/test wraps"]


def test_delete_of_a_callee_cites_the_test_as_its_caller(build_indexed_repo):
    repo = build_indexed_repo(SOURCES, name="exunit-delete-caller")

    p = preview_delete(repo, "cart.ex", "Cart/buy/1")

    assert (p.ok, p.error_code) == (False, "has_callers")
    assert {(SHOP_EX[c["start_byte"]:c["end_byte"]], c["in_symbol"])
            for c in p.callers} == {
        (b"Cart.buy(:item)", BUYS),
        (b"Cart.buy(:coupon)", COUPON),
    }
    assert (repo.root / "cart.ex").read_bytes() == CART_EX


def test_test_rename_is_refused_like_a_route(build_indexed_repo):
    repo = build_indexed_repo(SOURCES, name="exunit-rename")

    p = preview_rename(repo, "shop_test.exs", BUYS, "renamed")

    assert (p.ok, p.error_code) == (False, "unknown_target")
    assert (repo.root / "shop_test.exs").read_bytes() == SHOP_EX


def test_duplicate_test_names_stay_ambiguous(build_indexed_repo):
    source = (
        b"defmodule DupTest do\n"
        b"  use ExUnit.Case\n"
        b'  test "same" do\n'
        b"    :one\n"
        b"  end\n"
        b'  test "same" do\n'
        b"    :two\n"
        b"  end\n"
        b"end\n"
    )
    repo = build_indexed_repo({"dup_test.exs": source}, name="exunit-duplicate")
    np = "DupTest/test same"
    assert len([s for s in outline(repo, "dup_test.exs") if s["name_path"] == np]) == 2

    edit = preview_replace_body(repo, "dup_test.exs", np, ":three")
    rename = preview_rename(repo, "dup_test.exs", np, "renamed")

    assert (edit.ok, edit.error_code) == (False, "ambiguous_target")
    assert (rename.ok, rename.error_code) == (False, "ambiguous_target")
    assert (repo.root / "dup_test.exs").read_bytes() == source


def test_same_line_tests_do_not_delete_their_neighbour(build_indexed_repo):
    source = (
        b"defmodule LineTest do\n"
        b"  use ExUnit.Case\n"
        b'  test "first", do: :one; test "second", do: :two\n'
        b"end\n"
    )
    repo = build_indexed_repo({"line_test.exs": source}, name="exunit-same-line")
    assert set(_tests(repo, "line_test.exs")) == {
        "LineTest/test first", "LineTest/test second",
    }

    p = preview_delete(repo, "line_test.exs", "LineTest/test first")

    assert (p.ok, p.error_code) == (False, "ambiguous_target")
    assert (repo.root / "line_test.exs").read_bytes() == source


def test_renaming_a_callee_rewrites_its_refs_inside_tests(build_indexed_repo):
    repo = build_indexed_repo(SOURCES, name="exunit-callee-rename")

    p = preview_rename(repo, "cart.ex", "Cart/buy/1", "purchase")

    assert p.ok is True, p.error_code
    rewritten = p.new_sources["shop_test.exs"]
    assert rewritten.count(b"Cart.purchase") == 2
    assert b'Cart.buy(:item)' not in rewritten
    assert b'test "buys item"' in rewritten  # the test literal is untouched
    assert (repo.root / "shop_test.exs").read_bytes() == SHOP_EX  # preview only


def test_literal_name_escaping_cannot_collide(build_indexed_repo):
    source = (
        b"defmodule EscTest do\n"
        b"  use ExUnit.Case\n"
        b'  test "a/b" do\n'
        b"    :one\n"
        b"  end\n"
        b'  test "a%2Fb" do\n'
        b"    :two\n"
        b"  end\n"
        b"end\n"
    )
    repo = build_indexed_repo({"esc_test.exs": source}, name="exunit-escaping")

    assert set(_tests(repo, "esc_test.exs")) == {
        "EscTest/test a%2Fb", "EscTest/test a%252Fb",
    }


def test_extraction_stamp_reextracts_the_pre_exunit_store(build_indexed_repo):
    repo = build_indexed_repo(SOURCES, name="exunit-stamp")
    g = repo.graph
    assert ELIXIR_EXTRACT_STAMP == "8"
    # A store written by the plug-only extraction (stamp 7) must re-extract.
    g.conn.execute("MATCH (m:Meta {k: 'elixir_extract'}) SET m.v = '7'")

    invalidate_stale_elixir(g)

    assert _rows(g, "MATCH (m:Meta {k: 'elixir_extract'}) RETURN m.v") == [["8"]]
    assert _rows(
        g, "MATCH (f:File) WHERE f.lang = 'elixir' RETURN f.sha256"
    ) == [[""], [""], [""]]