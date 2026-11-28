"""Elixir defdelegate rename safety (bug:6de908c, Opus review finding).

``defdelegate foo(x), to: Target`` (no ``as:``) calls ``Target.foo/1``. A
rename of the TARGET must never rewrite the facade's ``foo`` token to the new
name (that silently breaks every ``Facade.foo`` caller). A rename of the
DELEGATE without ``as:`` retargets it to ``Target.<new>``, which is also
silent breakage. Both are refused with scope_uncertain. With ``as:`` present,
renaming the delegate changes only the delegate's own name.

Ground truth: the fixture bytes and the Elixir semantics (``defdelegate``
without ``as:`` targets the same name), pinned as literal expectations.
"""

from zhao.rename import preview_rename
from m2.conftest import build_indexed_repo  # noqa: F401 (fixture)
from m3.rename_util import disk_sources as _disk

FACADE_EX = (
    b"defmodule Facade do\n"
    b"  defdelegate foo(x), to: Target\n"
    b"  defdelegate live(x), to: Target, as: :live_bookmarks\n"
    b"end\n"
)

TARGET_EX = (
    b"defmodule Target do\n"
    b"  def foo(x), do: x\n"
    b"  def live_bookmarks(x), do: x\n"
    b"end\n"
)

USER_EX = (
    b"defmodule User do\n"
    b"  alias Facade\n"
    b"\n"
    b"  def go(x), do: Facade.foo(x)\n"
    b"  def go2(x), do: Facade.live(x)\n"
    b"end\n"
)

SOURCES = {"facade.ex": FACADE_EX, "target.ex": TARGET_EX, "user.ex": USER_EX}


def test_target_rename_without_as_is_refused(build_indexed_repo):
    repo = build_indexed_repo(SOURCES)
    pre = _disk(repo, SOURCES)

    p = preview_rename(repo, path="target.ex", name_path="Target/foo/1",
                       new_name="bar", strict=True)

    assert p.ok is False
    assert p.error_code == "scope_uncertain"
    assert any(u["file"] == "facade.ex" for u in p.uncertainty)
    assert _disk(repo, SOURCES) == pre


def test_target_rename_without_as_never_rewrites_facade_token(build_indexed_repo):
    repo = build_indexed_repo(SOURCES)

    p = preview_rename(repo, path="target.ex", name_path="Target/foo/1",
                       new_name="bar", strict=False)

    # non-strict applies provable sites only: the facade token is not one
    assert p.ok is True
    assert all(s["file"] != "facade.ex" for s in p.sites)
    assert "facade.ex" not in p.new_sources or (
        b"defdelegate foo(x), to: Target" in p.new_sources["facade.ex"]
    )


def test_target_rename_with_as_is_refused(build_indexed_repo):
    repo = build_indexed_repo(SOURCES)

    p = preview_rename(repo, path="target.ex", name_path="Target/live_bookmarks/1",
                       new_name="alive", strict=True)

    assert p.ok is False
    assert p.error_code == "scope_uncertain"


def test_delegate_rename_without_as_is_refused(build_indexed_repo):
    repo = build_indexed_repo(SOURCES)
    pre = _disk(repo, SOURCES)

    p = preview_rename(repo, path="facade.ex", name_path="Facade/foo/1",
                       new_name="baz", strict=True)

    assert p.ok is False
    assert p.error_code == "scope_uncertain"
    assert _disk(repo, SOURCES) == pre


def test_delegate_rename_without_as_carries_warning_when_not_strict(build_indexed_repo):
    repo = build_indexed_repo(SOURCES)

    p = preview_rename(repo, path="facade.ex", name_path="Facade/foo/1",
                       new_name="baz", strict=False)

    # non-strict applies the provable definition + caller sites, but the
    # silent retarget of the delegation is carried as an uncertainty warning
    assert p.ok is True
    assert any(u["file"] == "facade.ex" for u in p.uncertainty)


def test_delegate_rename_with_as_changes_only_delegate_name(build_indexed_repo):
    repo = build_indexed_repo(SOURCES)

    p = preview_rename(repo, path="facade.ex", name_path="Facade/live/1",
                       new_name="alive", strict=True)

    assert p.ok is True
    assert p.uncertainty == []
    assert p.new_sources["facade.ex"] == (
        b"defmodule Facade do\n"
        b"  defdelegate foo(x), to: Target\n"
        b"  defdelegate alive(x), to: Target, as: :live_bookmarks\n"
        b"end\n"
    )
    assert p.new_sources["user.ex"] == USER_EX.replace(b"Facade.live(x)", b"Facade.alive(x)")
    assert "target.ex" not in p.new_sources
