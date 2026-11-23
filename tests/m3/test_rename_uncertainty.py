"""M3.3 scope-uncertainty policy P2 — strict refusal with the uncertainty
list, non-strict apply with warnings (docs/specs/m3-tests.md §3 rows 4–5;
m3.md §3.3). Split from test_rename.py for the repository's <=500-line rule;
test bodies unchanged from the tester's red suite.

One trigger kind per fixture (conservative OVER-approximation: over-flagging
acceptable, under-flagging NOT):
- getattr dynamic string literal, attribute-call dispatch, one-hop re-export
  binding, local param shadow. Strict (the DEFAULT) refuses scope_uncertain
  on preview AND apply with the list, zero mutation. Non-strict applies the
  provable sites only (definition + resolved USES + resolving import
  bindings) and carries warnings == preview.uncertainty; uncertain bytes are
  never edited (0 false edits).
"""

from glyphon.read import uses
from glyphon.rename import apply_rename, preview_rename
from m2.conftest import build_indexed_repo, journal_entries  # noqa: F401 (fixture)
from m3.rename_util import (
    ATTR_SOURCES,
    GETATTR_SOURCES,
    REEXPORT_SOURCES,
    SHADOW_SOURCES,
    SHADOW_USER_BYTES,
    USER_BYTES,
    assert_uncertainty_shape,
    disk_sources as _disk,
    expected_sources,
    journal_rows,
    site_tuples as _tuples,
)


# --- strict scope-uncertainty refusal (m3-tests §3 row 4; P2) ----------------


def _assert_strict_refusal(repo, tmp_path, sources, path, name_path, new_name, old_name):
    pre = _disk(repo, sources)
    # no strict kwarg: the DEFAULT must be strict=true (m3.md §3.3)
    p = preview_rename(repo, path=path, name_path=name_path, new_name=new_name)
    a = apply_rename(repo, path=path, name_path=name_path, new_name=new_name)

    assert p.ok is False
    assert p.error_code == "scope_uncertain"
    assert a.applied is False
    assert a.error_code == "scope_uncertain"
    assert_uncertainty_shape(p.uncertainty, pre, old_name)
    assert a.uncertainty == p.uncertainty  # refusal carries the list unchanged
    assert _disk(repo, sources) == pre  # zero mutation
    assert journal_entries(tmp_path) == 0
    return p


def test_strict_getattr_uncertainty_refuses(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(GETATTR_SOURCES)
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "add")} == {
        ("caller.py", "use_add")
    }

    p = _assert_strict_refusal(
        repo, tmp_path, GETATTR_SOURCES, "arith.py", "add", "triple", "add"
    )

    # the dynamic access lives in the appended dyn() part, not the provable prefix
    assert any(
        u["file"] == "caller.py" and u["start_byte"] >= len(USER_BYTES)
        for u in p.uncertainty
    )


def test_strict_attribute_call_uncertainty_refuses(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(ATTR_SOURCES)
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "add")} == {
        ("caller.py", "use_add")
    }

    p = _assert_strict_refusal(
        repo, tmp_path, ATTR_SOURCES, "arith.py", "add", "triple", "add"
    )

    assert any(
        u["file"] == "caller.py" and u["start_byte"] >= len(USER_BYTES)
        for u in p.uncertainty
    )


def test_strict_reexport_uncertainty_refuses(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(REEXPORT_SOURCES)
    # one-hop resolution precondition (M3.1): user's call lands on pkg/mod.py:fn
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "fn")} == {
        ("user.py", "caller")
    }

    p = _assert_strict_refusal(
        repo, tmp_path, REEXPORT_SOURCES, "pkg/mod.py", "fn", "increment", "fn"
    )

    # the re-export binding itself is flagged (P2: re-exports are uncertain)
    assert any(u["file"] == "pkg/__init__.py" for u in p.uncertainty)


def test_strict_shadow_uncertainty_refuses(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(SHADOW_SOURCES)
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "add")} == {
        ("caller.py", "use_add")
    }

    p = _assert_strict_refusal(
        repo, tmp_path, SHADOW_SOURCES, "arith.py", "add", "triple", "add"
    )

    # the shadowing param/call lives in the appended shadow() part
    assert any(
        u["file"] == "caller.py" and u["start_byte"] >= len(USER_BYTES)
        for u in p.uncertainty
    )


# --- non-strict: apply with warnings (m3-tests §3 row 5) ---------------------


def test_non_strict_getattr_applies_with_warnings(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(GETATTR_SOURCES)
    pre = _disk(repo, GETATTR_SOURCES)

    p = preview_rename(repo, path="arith.py", name_path="add", new_name="triple", strict=False)
    assert p.ok is True
    assert p.uncertainty  # preview surfaces the same list

    res = apply_rename(repo, path="arith.py", name_path="add", new_name="triple", strict=False)

    assert res.applied is True
    assert res.warnings == p.uncertainty  # explicit warnings in the result
    # provable sites ONLY: def + import + the use_add call (hand-verified)
    assert _tuples(p.sites) == [("arith.py", 4, 7), ("caller.py", 18, 21), ("caller.py", 49, 52)]
    expected = expected_sources(pre, p.sites, "add", "triple")
    assert _disk(repo, GETATTR_SOURCES) == expected
    # the dynamic string literal is NOT edited (0 false edits)
    assert b'getattr(obj, "add")' in (repo.root / "caller.py").read_bytes()
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "triple")} == {
        ("caller.py", "use_add")
    }
    assert len(journal_rows(tmp_path)) == 2


def test_non_strict_shadow_preserves_shadow_bytes(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(SHADOW_SOURCES)
    pre = _disk(repo, SHADOW_SOURCES)

    p = preview_rename(repo, path="arith.py", name_path="add", new_name="triple", strict=False)
    assert p.ok is True
    res = apply_rename(repo, path="arith.py", name_path="add", new_name="triple", strict=False)

    assert res.applied is True
    assert res.warnings == p.uncertainty and res.warnings
    expected = expected_sources(pre, p.sites, "add", "triple")
    assert _disk(repo, SHADOW_SOURCES) == expected
    # the WHOLE shadow function (param + call) survives byte-for-byte
    assert (repo.root / "caller.py").read_bytes().endswith(
        SHADOW_USER_BYTES[len(USER_BYTES):]
    )
    # shadow's call targets the local param, never the renamed symbol
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "triple")} == {
        ("caller.py", "use_add")
    }


def test_non_strict_reexport_renames_provable_binding(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(REEXPORT_SOURCES)

    p = preview_rename(repo, path="pkg/mod.py", name_path="fn", new_name="increment", strict=False)
    assert p.ok is True
    assert p.uncertainty

    res = apply_rename(repo, path="pkg/mod.py", name_path="fn", new_name="increment", strict=False)

    assert res.applied is True
    assert res.warnings == p.uncertainty and res.warnings
    # provable sites include the one-hop re-export binding: leaving it stale
    # would break the provable consumer (uses(increment) must stay complete)
    assert (repo.root / "pkg/__init__.py").read_bytes() == b"from .mod import increment\n"
    assert (repo.root / "pkg/mod.py").read_bytes() == b"def increment(x):\n    return x + 1\n"
    assert (repo.root / "user.py").read_bytes() == (
        b"from pkg import increment\n\ndef caller(x):\n    return increment(x)\n"
    )
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "increment")} == {
        ("user.py", "caller")
    }
    assert uses(repo, "fn") == []
    assert len(journal_rows(tmp_path)) == 3
