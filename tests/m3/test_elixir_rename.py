"""Elixir rename tests — docs/specs/elixir-pack.md §6/§8 (bug f6fc93e).

Red-first: the Elixir pack and the arity-aware rename identifier (rename.py
edit) do not exist yet. Ground truth: fixture bytes + the independent
whole-word / reverse-offset splice oracles from m3.rename_util, never the
implementation.

Pinned behavior:
- A multi-clause function is ONE symbol: rename covers the first clause's
  name (definition site) AND every later clause head (clause-head refs are
  USES sites, though read.uses filters them from caller lists — issue #43),
  all resolved callers, and &Mod.fun/arity captures.
- The rename identifier of ``Keeper/note/2`` is ``note`` (arity is a
  name_path segment, not part of the identifier).
- Prose occurrences (docs) are P2 uncertainty: strict refuses, non-strict
  applies provable sites with warnings.
"""

from zhao.read import uses
from zhao.rename import RenameApply, RenamePreview, apply_rename, preview_rename
from m2.conftest import build_indexed_repo  # noqa: F401 (fixture)
from m3.rename_util import (
    assert_sites_shape,
    disk_sources as _disk,
    expected_sources,
    site_tuples as _tuples,
    whole_word_sites,
)

from m3.write_ops_util import _sha


# --- clean corpus: multi-clause def + qualified caller + capture -------------

KEEPER_EX = (
    b"defmodule Keeper do\n"
    b"  def note(store, text) when is_binary(text), do: {:ok, text}\n"
    b"  def note(_store, _none), do: :ok\n"
    b"end\n"
)

USER_EX = (
    b"defmodule User do\n"
    b"  alias Keeper\n"
    b"\n"
    b"  def go(store, text), do: Keeper.note(store, text)\n"
    b"  def cap, do: &Keeper.note/2\n"
    b"end\n"
)

CLEAN_SOURCES = {"keeper.ex": KEEPER_EX, "user.ex": USER_EX}

# prose "note" inside a doc string: not a site, must surface as uncertainty
PROSE_KEEPER_EX = (
    b"defmodule Keeper do\n"
    b'  @doc "takes a note"\n'
    b"  def note(store, text), do: {:ok, text}\n"
    b"end\n"
)
PROSE_SOURCES = {"keeper.ex": PROSE_KEEPER_EX, "user.ex": USER_EX}

# same module already declares record/2: renaming note -> record collides
COLLIDE_KEEPER_EX = (
    b"defmodule Keeper do\n"
    b"  def note(store, text), do: {:ok, text}\n"
    b"  def record(_store, _none), do: :ok\n"
    b"end\n"
)
COLLIDE_SOURCES = {"keeper.ex": COLLIDE_KEEPER_EX, "user.ex": USER_EX}

# --- single-file module at byte 0 (bug 0032af8) -------------------------------
# The defmodule CALL starts at offset 0, exactly where the source root starts:
# the pack's definition-name walk returned the root, definition_range fell
# back to [0, len(name)] — the `def` of `defmodule` — and the splice produced
# unparsable Elixir, so preview_rename refused syntax_rejected.

SOLO_FOO_EX = b"defmodule Foo do\n  def a(x), do: x\nend\n"
SOLO_FOO_SOURCES = {"foo.ex": SOLO_FOO_EX}

# same, with a __MODULE__ hop (a resolved USES edge onto the module symbol
# whose ref text never matches the renamed name — skipped by design, §6)
SOLO_MODPSEUDO_EX = b"defmodule Foo do\n  def ident(y), do: __MODULE__\nend\n"
SOLO_MODPSEUDO_SOURCES = {"foo.ex": SOLO_MODPSEUDO_EX}

# --- remote capture inside an anon-call receiver (bug 1549fc6, issue #15) ----
# Mirrors the Mirai repro: grouped alias, zero-arity def, and the capture
# passed through `(cfg[:redispatch] || (&Incident.redispatch_open/0)).()`.
# While the walk dropped refs under an anonymous-call receiver (bug 557e08d),
# the capture was invisible: strict preview returned ONLY the definition site
# with empty uncertainty — follow_through.ex never entered the affected set,
# so the uncertainty scan could not report it either. Compiling the
# definition-only preview leaves the capture raising UndefinedFunctionError.

REDISPATCH_INCIDENT_EX = (
    b"defmodule MiraiRedux.Incident do\n"
    b"  def redispatch_open do\n"
    b"    :ok\n"
    b"  end\n"
    b"end\n"
)
REDISPATCH_SWEEP_EX = (
    b"defmodule MiraiRedux.FollowThrough do\n"
    b"  alias MiraiRedux.{Hippocampus, Incident, Store}\n"
    b"\n"
    b"  def sweep(cfg) do\n"
    b"    (cfg[:redispatch] || (&Incident.redispatch_open/0)).()\n"
    b"  end\n"
    b"end\n"
)
REDISPATCH_SOURCES = {
    "lib/mirai_redux/incident.ex": REDISPATCH_INCIDENT_EX,
    "lib/mirai_redux/follow_through.ex": REDISPATCH_SWEEP_EX,
}

# attribute rename: definition + attribute-read ref
ATTR_EX = (
    b"defmodule Attr do\n"
    b"  @multiplier 2\n"
    b"\n"
    b"  def double(x), do: x * @multiplier\n"
    b"end\n"
)
ATTR_SOURCES = {"attr.ex": ATTR_EX}


def _ww_sites(sources, name):
    return [
        {"file": f, "start_byte": sb, "end_byte": eb}
        for f in sorted(sources)
        for sb, eb in whole_word_sites(sources[f], name)
    ]


def test_clean_rename_covers_clauses_callers_and_captures(build_indexed_repo):
    repo = build_indexed_repo(CLEAN_SOURCES)
    pre = _disk(repo, CLEAN_SOURCES)
    # corpus ground truth: both callers resolve pre-rename. The clause-head
    # refs stay indexed (rename sites below prove them) but #43 keeps the
    # definition out of its own caller list.
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "Keeper/note/2")} == {
        ("user.ex", "User/go/2"),         # qualified call
        ("user.ex", "User/cap/0"),        # &Keeper.note/2 capture
    }

    p = preview_rename(repo, path="keeper.ex", name_path="Keeper/note/2",
                       new_name="record")

    assert isinstance(p, RenamePreview)
    assert p.ok is True
    assert p.error_code is None
    # the rename identifier is `note`, never `note/2` (arity segment stripped)
    assert_sites_shape(p.sites, pre, "note")
    # 0 missed / 0 extra: definition + clause 2 head + call + capture
    assert _tuples(p.sites) == _tuples(_ww_sites(pre, "note"))
    assert sum(1 for s in p.sites if s["kind"] == "definition") == 1
    assert p.uncertainty == []
    assert p.new_sources == expected_sources(pre, p.sites, "note", "record")
    assert set(p.new_sources) == set(CLEAN_SOURCES)
    assert p.bytes_changed > 0
    assert _disk(repo, CLEAN_SOURCES) == pre  # preview: zero mutation


def test_clean_apply_reindexes_and_reresolves(build_indexed_repo):
    repo = build_indexed_repo(CLEAN_SOURCES)
    pre = _disk(repo, CLEAN_SOURCES)
    p = preview_rename(repo, path="keeper.ex", name_path="Keeper/note/2",
                       new_name="record")
    assert p.ok is True

    res = apply_rename(repo, path="keeper.ex", name_path="Keeper/note/2",
                       new_name="record")

    assert isinstance(res, RenameApply)
    assert res.applied is True
    assert res.error_code is None
    expected = expected_sources(pre, p.sites, "note", "record")
    assert _disk(repo, CLEAN_SOURCES) == expected  # all four sites rewritten
    assert res.new_revisions == {f: _sha(b) for f, b in expected.items()}
    # resolution complete under the new name, gone under the old (#43: the
    # definition head is not a use of itself; the renamer sites are above)
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "Keeper/record/2")} == {
        ("user.ex", "User/go/2"),
        ("user.ex", "User/cap/0"),
    }
    assert uses(repo, "Keeper/note/2") == []


def test_prose_occurrence_is_strict_uncertainty(build_indexed_repo):
    repo = build_indexed_repo(PROSE_SOURCES)
    pre = _disk(repo, PROSE_SOURCES)

    p = preview_rename(repo, path="keeper.ex", name_path="Keeper/note/2",
                       new_name="record", strict=True)

    assert p.ok is False
    assert p.error_code == "scope_uncertain"
    assert p.uncertainty and all(
        u["reason"] == "unresolved_occurrence" for u in p.uncertainty
    )
    # the doc-string "note" is the only non-site occurrence
    assert len(p.uncertainty) == len(_ww_sites(pre, "note")) - len(p.sites) == 1
    # strict preview mutated nothing
    assert _disk(repo, PROSE_SOURCES) == pre


def test_prose_non_strict_applies_provable_sites(build_indexed_repo):
    repo = build_indexed_repo(PROSE_SOURCES)
    pre = _disk(repo, PROSE_SOURCES)

    res = apply_rename(repo, path="keeper.ex", name_path="Keeper/note/2",
                       new_name="record", strict=False)

    assert res.applied is True
    assert res.warnings == res.uncertainty and res.uncertainty  # carried, not hidden
    # provable sites only: the doc string still says "note"
    after = _disk(repo, PROSE_SOURCES)
    assert b'"takes a note"' in after["keeper.ex"]
    assert b"def record(store, text)" in after["keeper.ex"]
    assert b"Keeper.record(store, text)" in after["user.ex"]
    assert b"&Keeper.record/2" in after["user.ex"]


def test_same_name_arity_collision_refused(build_indexed_repo):
    repo = build_indexed_repo(COLLIDE_SOURCES)

    p = preview_rename(repo, path="keeper.ex", name_path="Keeper/note/2",
                       new_name="record")

    assert p.ok is False
    assert p.error_code == "collision"


def test_attribute_rename_covers_definition_and_reads(build_indexed_repo):
    repo = build_indexed_repo(ATTR_SOURCES)
    pre = _disk(repo, ATTR_SOURCES)
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "Attr/@multiplier")} == {
        ("attr.ex", "Attr/double/1")
    }

    p = preview_rename(repo, path="attr.ex", name_path="Attr/@multiplier",
                       new_name="@factor")

    assert p.ok is True
    assert_sites_shape(p.sites, pre, "@multiplier")
    assert _tuples(p.sites) == _tuples(_ww_sites(pre, "@multiplier"))
    assert p.uncertainty == []
    assert p.new_sources == expected_sources(pre, p.sites, "@multiplier", "@factor")

    res = apply_rename(repo, path="attr.ex", name_path="Attr/@multiplier",
                       new_name="@factor")
    assert res.applied is True
    after = _disk(repo, ATTR_SOURCES)
    assert b"@factor 2" in after["attr.ex"]
    assert b"x * @factor" in after["attr.ex"]
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "Attr/@factor")} == {
        ("attr.ex", "Attr/double/1")
    }


def test_single_file_module_at_byte_zero_renames(build_indexed_repo):
    """Regression (bug 0032af8): `defmodule Foo do ... end` as the FIRST
    construct in a file renames cleanly — the definition site is the alias,
    not the `def` keyword prefix of `defmodule`."""
    repo = build_indexed_repo(SOLO_FOO_SOURCES)
    pre = _disk(repo, SOLO_FOO_SOURCES)

    p = preview_rename(repo, path="foo.ex", name_path="Foo", new_name="Renamed")

    assert p.ok is True, p.error_code
    assert p.error_code is None
    assert_sites_shape(p.sites, pre, "Foo")
    assert _tuples(p.sites) == _tuples(_ww_sites(pre, "Foo"))
    assert sum(1 for s in p.sites if s["kind"] == "definition") == 1
    assert p.uncertainty == []
    assert p.new_sources == expected_sources(pre, p.sites, "Foo", "Renamed")
    assert p.new_sources["foo.ex"] == SOLO_FOO_EX.replace(b"Foo", b"Renamed")
    assert _disk(repo, SOLO_FOO_SOURCES) == pre  # preview: zero mutation

    res = apply_rename(repo, path="foo.ex", name_path="Foo", new_name="Renamed")
    assert res.applied is True, res.error_code
    assert _disk(repo, SOLO_FOO_SOURCES) == p.new_sources


def test_single_file_module_at_byte_zero_with_module_pseudo(build_indexed_repo):
    """Same gate with a resolved __MODULE__ USES edge on the module: the
    hop is skipped (ref text != old name, §6) and never becomes a site."""
    repo = build_indexed_repo(SOLO_MODPSEUDO_SOURCES)
    pre = _disk(repo, SOLO_MODPSEUDO_SOURCES)
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "Foo")} == {
        ("foo.ex", "Foo/ident/1")
    }  # corpus ground truth: the hop exists pre-rename

    p = preview_rename(repo, path="foo.ex", name_path="Foo", new_name="Renamed")

    assert p.ok is True, p.error_code
    assert_sites_shape(p.sites, pre, "Foo")
    assert _tuples(p.sites) == _tuples(_ww_sites(pre, "Foo"))  # alias only
    assert p.new_sources == expected_sources(pre, p.sites, "Foo", "Renamed")
    assert b"__MODULE__" in p.new_sources["foo.ex"]  # untouched, by design

    res = apply_rename(repo, path="foo.ex", name_path="Foo", new_name="Renamed")
    assert res.applied is True, res.error_code
    after = _disk(repo, SOLO_MODPSEUDO_SOURCES)
    assert after["foo.ex"] == SOLO_MODPSEUDO_EX.replace(b"Foo", b"Renamed")
    # (post-apply re-resolution of the __MODULE__ hop is broken for ANY
    # module rename, byte-offset-independent, pre-existing on main — pinned
    # under #13, not this fix.)


def test_remote_capture_in_anon_call_receiver_renames(build_indexed_repo):
    """Regression (bug 1549fc6, issue #15): strict rename covers the remote
    capture &Incident.redispatch_open/0 nested in an anon-call receiver."""
    repo = build_indexed_repo(REDISPATCH_SOURCES)
    pre = _disk(repo, REDISPATCH_SOURCES)
    # corpus ground truth: the capture resolves as a caller pre-rename (#43:
    # the clause-head ref stays indexed for rename, not reported by uses)
    assert {(h["file"], h["in_symbol"]) for h in
            uses(repo, "MiraiRedux.Incident/redispatch_open/0")} == {
        ("lib/mirai_redux/follow_through.ex",
         "MiraiRedux.FollowThrough/sweep/1"),           # remote capture
    }

    p = preview_rename(repo, path="lib/mirai_redux/incident.ex",
                       name_path="MiraiRedux.Incident/redispatch_open/0",
                       new_name="redispatch_pending")

    assert isinstance(p, RenamePreview)
    assert p.ok is True, p.error_code
    assert p.error_code is None
    assert_sites_shape(p.sites, pre, "redispatch_open")
    # 0 missed / 0 extra: definition name + the capture identifier, and the
    # cfg[:redispatch] keyword is NOT a site (boundary rule holds)
    assert _tuples(p.sites) == _tuples(_ww_sites(pre, "redispatch_open"))
    assert sum(1 for s in p.sites if s["kind"] == "definition") == 1
    assert any(s["file"] == "lib/mirai_redux/follow_through.ex"
               and s["kind"] == "use" for s in p.sites)
    assert p.uncertainty == []
    assert p.new_sources == expected_sources(
        pre, p.sites, "redispatch_open", "redispatch_pending")
    assert b"&Incident.redispatch_pending/0" in \
        p.new_sources["lib/mirai_redux/follow_through.ex"]
    assert _disk(repo, REDISPATCH_SOURCES) == pre  # preview: zero mutation


def test_remote_capture_apply_reindexes_capture_under_new_name(build_indexed_repo):
    """Apply side of bug 1549fc6: both files rewritten, one reindex, and the
    capture re-resolves under the new name_path (old name_path is gone)."""
    repo = build_indexed_repo(REDISPATCH_SOURCES)
    pre = _disk(repo, REDISPATCH_SOURCES)
    p = preview_rename(repo, path="lib/mirai_redux/incident.ex",
                       name_path="MiraiRedux.Incident/redispatch_open/0",
                       new_name="redispatch_pending")
    assert p.ok is True

    res = apply_rename(repo, path="lib/mirai_redux/incident.ex",
                       name_path="MiraiRedux.Incident/redispatch_open/0",
                       new_name="redispatch_pending")

    assert isinstance(res, RenameApply)
    assert res.applied is True, res.error_code
    after = _disk(repo, REDISPATCH_SOURCES)
    assert b"def redispatch_pending do" in after["lib/mirai_redux/incident.ex"]
    assert b"(&Incident.redispatch_pending/0)" in after["lib/mirai_redux/follow_through.ex"]
    assert b"redispatch_open" not in after["lib/mirai_redux/incident.ex"]
    assert b"redispatch_open" not in after["lib/mirai_redux/follow_through.ex"]
    assert after == expected_sources(pre, p.sites, "redispatch_open",
                                     "redispatch_pending")
    assert {(h["file"], h["in_symbol"]) for h in
            uses(repo, "MiraiRedux.Incident/redispatch_pending/0")} == {
        ("lib/mirai_redux/follow_through.ex",
         "MiraiRedux.FollowThrough/sweep/1"),
    }
    assert uses(repo, "MiraiRedux.Incident/redispatch_open/0") == []
