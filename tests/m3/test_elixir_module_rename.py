"""Elixir module rename across files (bugs 0032af8, 2504510).

0032af8 (fixed on main, pinned here as the definition-range regression): the
defmodule name resolved through a pre-order walk that returned the ``source``
root (it shares the module's start byte 0); the fallback span spliced over
``def`` in ``defmodule`` and the apply was refused as syntax_rejected.

2504510: alias NODES were never extracted as refs, so a module rename saw no
USES edges for ``alias Foo`` / ``Foo.a(1)`` / ``%Foo{}`` in other files,
rewrote only the defmodule and reported ok:true — silently partial. The pack
now extracts module references (``mod:<dotfree np>`` targets that resolve to
the module symbol through per-node virtual import sites); the core rename
additionally scans every indexed Elixir file for whole-word residue of the
module's last segment, so a strict rename refuses with scope_uncertain
instead of going partial, and non-strict applies the provable sites only
(strings and comments are never sites).
"""

from zhao.read import uses, where
from zhao.rename import apply_rename, preview_rename
from m2.conftest import build_indexed_repo  # noqa: F401 (fixture)
from m3.rename_util import site_tuples as _tuples, whole_word_sites as _ww


SINGLE = b"defmodule Foo do\n  def a(x), do: x\nend\n"

USER_ALIAS_CALL = b"defmodule User do\n  alias Foo\n  def go, do: Foo.a(1)\nend\n"


def _disk(repo, sources):
    return {f: (repo.root / f).read_bytes() for f in sources}


# --- definition range (bug 0032af8) -------------------------------------------


def test_single_file_module_rename_produces_exact_source(build_indexed_repo):
    repo = build_indexed_repo({"foo.ex": SINGLE})
    p = preview_rename(repo, path="foo.ex", name_path="Foo", new_name="Bar")

    assert p.ok is True
    assert p.error_code is None
    assert [(s["start_byte"], s["end_byte"]) for s in p.sites] == [(10, 13)]
    assert p.new_sources == {
        "foo.ex": b"defmodule Bar do\n  def a(x), do: x\nend\n"
    }


def test_dotted_module_rename_replaces_whole_alias_only(build_indexed_repo):
    src = b"defmodule A.B do\n  def f(x), do: x\nend\n"
    repo = build_indexed_repo({"a_b.ex": src})
    p = preview_rename(repo, path="a_b.ex", name_path="A.B", new_name="A.C")

    assert p.ok is True
    assert p.new_sources == {
        "a_b.ex": b"defmodule A.C do\n  def f(x), do: x\nend\n"
    }


def test_nested_module_rename_touches_only_inner_name(build_indexed_repo):
    src = (
        b"defmodule Outer do\n"
        b"  defmodule Inner do\n"
        b"    def a(x), do: x\n"
        b"  end\n"
        b"end\n"
    )
    repo = build_indexed_repo({"o.ex": src})
    p = preview_rename(repo, path="o.ex", name_path="Outer.Inner", new_name="Other")

    assert p.ok is True
    assert p.new_sources == {
        "o.ex": (
            b"defmodule Outer do\n"
            b"  defmodule Other do\n"
            b"    def a(x), do: x\n"
            b"  end\n"
            b"end\n"
        )
    }


# --- cross-file sites (bug 2504510, was the strict xfail) ----------------------


def test_cross_file_module_rename_renames_alias_and_qualifier(build_indexed_repo):
    sources = {"foo.ex": SINGLE, "user.ex": USER_ALIAS_CALL}
    repo = build_indexed_repo(sources)
    pre = _disk(repo, sources)
    p = preview_rename(repo, path="foo.ex", name_path="Foo", new_name="Bar")

    assert p.ok is True, p.error_code
    assert p.uncertainty == []
    # every whole-word "Foo" is a site: def + alias + remote qualifier
    assert _tuples(p.sites) == [
        (f, sb, eb) for f in sorted(pre) for sb, eb in _ww(pre[f], "Foo")
    ]
    assert sum(1 for s in p.sites if s["kind"] == "definition") == 1
    assert p.new_sources["foo.ex"] == b"defmodule Bar do\n  def a(x), do: x\nend\n"
    assert p.new_sources["user.ex"] == (
        b"defmodule User do\n  alias Bar\n  def go, do: Bar.a(1)\nend\n"
    )

    res = apply_rename(repo, path="foo.ex", name_path="Foo", new_name="Bar")

    assert res.applied is True, res.error_code
    assert _disk(repo, sources) == p.new_sources
    # Old-name symbols/refs are gone. Forward re-resolution onto the module
    # symbol needs the conventional file path (bar.ex), which no rename
    # creates — pre-existing for module renames (pinned under #13); a follow-
    # up rename then refuses via test_unmapped_module_alias_refuses_* below.
    assert uses(repo, "Foo") == []
    assert any(h["name_path"] == "Bar" for h in where(repo, "Bar"))


def test_alias_as_binding_keeps_bound_name(build_indexed_repo):
    user = b"defmodule User do\n  alias Foo, as: Z\n  def go, do: Z.a(1)\nend\n"
    sources = {"foo.ex": SINGLE, "user.ex": user}
    repo = build_indexed_repo(sources)
    p = preview_rename(repo, path="foo.ex", name_path="Foo", new_name="Bar")

    assert p.ok is True, p.error_code
    assert p.uncertainty == []
    # the referenced module name is rewritten; the bound short name is not
    assert p.new_sources["user.ex"] == (
        b"defmodule User do\n  alias Bar, as: Z\n  def go, do: Z.a(1)\nend\n"
    )


def test_struct_behaviour_use_import_require_capture_sites(build_indexed_repo):
    user = (
        b"defmodule User do\n"
        b"  alias Foo\n"
        b"  use Foo\n"
        b"  import Foo\n"
        b"  require Foo\n"
        b"  @behaviour Foo\n"
        b"  def go(a), do: Foo.a(1) + a.x + Foo.b(2)\n"
        b"  def cap, do: &Foo.a/1\n"
        b"  def st, do: %Foo{}\n"
        b"  def lst, do: [Foo]\n"
        b"end\n"
    )
    sources = {"foo.ex": SINGLE, "user.ex": user}
    repo = build_indexed_repo(sources)
    pre = _disk(repo, sources)
    p = preview_rename(repo, path="foo.ex", name_path="Foo", new_name="Bar")

    assert p.ok is True, p.error_code
    assert p.uncertainty == []
    assert _tuples(p.sites) == [
        (f, sb, eb) for f in sorted(pre) for sb, eb in _ww(pre[f], "Foo")
    ]
    assert len([s for s in p.sites if s["file"] == "user.ex"]) == 10
    assert b"Foo" not in p.new_sources["user.ex"]
    assert p.new_sources["user.ex"].count(b"Bar") == 10
    assert p.new_sources["user.ex"].startswith(
        b"defmodule User do\n  alias Bar\n  use Bar\n  import Bar\n"
        b"  require Bar\n  @behaviour Bar\n"
    )


def test_head_pattern_struct_is_a_site(build_indexed_repo):
    user = b"defmodule User do\n  def handle(%Foo{} = f), do: f.id\nend\n"
    sources = {"foo.ex": SINGLE, "user.ex": user}
    repo = build_indexed_repo(sources)
    p = preview_rename(repo, path="foo.ex", name_path="Foo", new_name="Bar")

    assert p.ok is True, p.error_code
    assert p.new_sources["user.ex"] == (
        b"defmodule User do\n  def handle(%Bar{} = f), do: f.id\nend\n"
    )


def test_dotted_remote_qualifier_rename_across_files(build_indexed_repo):
    src = b"defmodule A.B do\n  def f(x), do: x\nend\n"
    user = b"defmodule U do\n  alias A.B\n  def go, do: A.B.f(1)\nend\n"
    sources = {"a/b.ex": src, "u.ex": user}
    repo = build_indexed_repo(sources)
    p = preview_rename(repo, path="a/b.ex", name_path="A.B", new_name="A.C")

    assert p.ok is True, p.error_code
    assert p.uncertainty == []
    assert p.new_sources["a/b.ex"] == b"defmodule A.C do\n  def f(x), do: x\nend\n"
    assert p.new_sources["u.ex"] == (
        b"defmodule U do\n  alias A.C\n  def go, do: A.C.f(1)\nend\n"
    )


def test_nested_module_rename_keeps_prefix_in_cross_file_alias(build_indexed_repo):
    src = (
        b"defmodule Outer do\n"
        b"  defmodule Inner do\n"
        b"    def a(x), do: x\n"
        b"  end\n"
        b"end\n"
    )
    user = b"defmodule U do\n  alias Outer.Inner\n  def go, do: Outer.Inner.a(1)\nend\n"
    sources = {"outer/inner.ex": src, "u.ex": user}
    repo = build_indexed_repo(sources)
    p = preview_rename(
        repo, path="outer/inner.ex", name_path="Outer.Inner", new_name="Other"
    )

    assert p.ok is True, p.error_code
    assert p.uncertainty == []
    assert p.new_sources["outer/inner.ex"] == src.replace(b"Inner", b"Other")
    # only the renamed module segment changes; the enclosing prefix survives
    assert p.new_sources["u.ex"] == (
        b"defmodule U do\n  alias Outer.Other\n  def go, do: Outer.Other.a(1)\nend\n"
    )


# --- strict refusal (bug 2504510 item 1): never a silent partial --------------


def test_strict_module_rename_refuses_on_unresolved_occurrence(build_indexed_repo):
    user = b'defmodule User do\n  def go, do: "Foo" <> to_string(1)\nend\n'
    repo = build_indexed_repo({"foo.ex": SINGLE, "user.ex": user})
    pre = _disk(repo, {"foo.ex": SINGLE, "user.ex": user})
    p = preview_rename(repo, path="foo.ex", name_path="Foo", new_name="Bar")

    assert p.ok is False
    assert p.error_code == "scope_uncertain"
    at = user.index(b"Foo")
    assert [(u["file"], u["start_byte"], u["end_byte"]) for u in p.uncertainty] == [
        ("user.ex", at, at + 3)
    ]
    for u in p.uncertainty:
        assert u["reason"] == "unresolved_module_occurrence"
    assert _disk(repo, {"foo.ex": SINGLE, "user.ex": user}) == pre  # zero mutation


def test_dotted_module_rename_scans_last_segment(build_indexed_repo):
    src = b"defmodule A.B do\n  def f(x), do: x\nend\n"
    user = b'defmodule U do\n  def g, do: "see B"\nend\n'
    repo = build_indexed_repo({"a_b.ex": src, "u.ex": user})
    p = preview_rename(repo, path="a_b.ex", name_path="A.B", new_name="A.C")

    assert p.error_code == "scope_uncertain"
    assert [u["file"] for u in p.uncertainty] == ["u.ex"]


def test_unmapped_module_alias_refuses_instead_of_partial(build_indexed_repo):
    """The exact silent-partial case: Foo lives in a non-conventional path, so
    no conventional-file resolution exists and user.ex collects no USES edge —
    the repo-wide scan must still refuse a strict rename."""
    sources = {"weird/place/foo.ex": SINGLE, "user.ex": USER_ALIAS_CALL}
    repo = build_indexed_repo(sources)
    pre = _disk(repo, sources)
    p = preview_rename(repo, path="weird/place/foo.ex", name_path="Foo", new_name="Bar")

    assert p.ok is False
    assert p.error_code == "scope_uncertain"
    assert [u["file"] for u in p.uncertainty] == ["user.ex", "user.ex"]
    assert _disk(repo, sources) == pre


def test_non_strict_rewrites_sites_not_prose(build_indexed_repo):
    user = (
        b"defmodule User do\n"
        b"  alias Foo\n"
        b'  @doc "works like Foo but better"\n'
        b"  def go, do: Foo.a(1)\n"
        b"end\n"
    )
    sources = {"foo.ex": SINGLE, "user.ex": user}
    repo = build_indexed_repo(sources)

    strict = preview_rename(repo, path="foo.ex", name_path="Foo", new_name="Bar")
    assert strict.ok is False
    assert strict.error_code == "scope_uncertain"
    assert all(u["reason"] == "unresolved_occurrence" for u in strict.uncertainty)

    res = apply_rename(repo, path="foo.ex", name_path="Foo", new_name="Bar",
                       strict=False)

    assert res.applied is True, res.error_code
    assert res.warnings == res.uncertainty and res.uncertainty  # carried, not hidden
    after = _disk(repo, sources)
    # provable sites rewritten, the doc string still says Foo
    assert after["foo.ex"] == b"defmodule Bar do\n  def a(x), do: x\nend\n"
    assert after["user.ex"] == (
        b"defmodule User do\n"
        b"  alias Bar\n"
        b'  @doc "works like Foo but better"\n'
        b"  def go, do: Bar.a(1)\n"
        b"end\n"
    )
