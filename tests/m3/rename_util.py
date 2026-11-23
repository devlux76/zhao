"""Shared helpers + corpus constants for the M3.3 rename tests
(docs/specs/m3-tests.md §3; m3.md §3.3).

Pure: imports NO glyphon.rename code, so this module stays importable while
the rename module is absent (red-first collection errors live in the test
modules). Ground truth is fixture bytes + independent oracles:

- whole_word_sites: every whole-word identifier occurrence of a name in a
  byte string (regex with identifier boundaries). For CLEAN rename fixtures
  the graph-checked site set MUST equal this set in every affected file —
  the name never appears in strings/comments/shadows there, so any missed
  or extra site is a gate failure. `use_add` deliberately contains `add` as
  a substring: a naive text replace would corrupt it (0-false-edits proof).
- splice_sites: independent reverse-offset splice of new_name at exactly the
  listed ranges; the expected post-image bytes, never the implementation's.

Uncertainty fixtures (getattr / attribute call / re-export / shadow) carry
the name in NON-provable places too, so their expected bytes are spliced at
the explicitly listed provable sites only (whole_word=False).
"""

import re
import sqlite3
from pathlib import Path

# --- clean cross-file corpus (def + resolved importer/caller) ---------------

LIB_BYTES = b"def add(a, b):\n    return a + b\n"
USER_BYTES = (
    b"from arith import add\n"
    b"\n"
    b"def use_add():\n"
    b"    return add(1, 2)\n"
)
CLEAN_SOURCES = {"arith.py": LIB_BYTES, "caller.py": USER_BYTES}

# --- method rename: resolved callers are SAME-FILE (rule 1 scope prefix) ----
# Calc/quad calls double twice; both refs resolve to Calc/double (probed).

METHOD_BYTES = (
    b"class Calc:\n"
    b"    def double(self, x):\n"
    b"        return x * 2\n"
    b"\n"
    b"    def quad(self, x):\n"
    b"        return double(double(x))\n"
)
METHOD_SOURCES = {"core.py": METHOD_BYTES}

# module-level `triple` exists: renaming Calc/double -> Calc/triple must NOT
# collide (different scope), while Calc/double -> Calc/quad MUST collide.
METHOD_COLLIDE_BYTES = METHOD_BYTES + b"\ndef triple(x):\n    return x * 3\n"

# --- src-layout package callers (M3.1 recall dependency) --------------------

PKG_MOD_BYTES = b"def fn(x):\n    return x + 1\n"
PKG_IMPORTER_BYTES = (
    b"from pkg.mod import fn\n"
    b"\n"
    b"def caller(x):\n"
    b"    return fn(x)\n"
)
PACKAGE_SOURCES = {
    "src/pkg/__init__.py": b"",
    "src/pkg/mod.py": PKG_MOD_BYTES,
    "src/deep/importer.py": PKG_IMPORTER_BYTES,
}

# --- aliased import: rename the SOURCE name, never the alias ----------------

ALIAS_USER_BYTES = (
    b"from arith import add as plus\n"
    b"\n"
    b"def use(a, b):\n"
    b"    return plus(a, b)\n"
)
ALIAS_SOURCES = {"arith.py": LIB_BYTES, "caller.py": ALIAS_USER_BYTES}

# --- collision fixtures ------------------------------------------------------

COLLIDE_LIB_BYTES = LIB_BYTES + b"\ndef sub(a, b):\n    return a - b\n"
COLLIDE_DEF_SOURCES = {"arith.py": COLLIDE_LIB_BYTES, "caller.py": USER_BYTES}
# caller binds `mul` at module scope: renaming add -> mul collides THERE.
COLLIDE_USER_BYTES = (
    b"from arith import add\n"
    b"\n"
    b"def mul():\n"
    b"    return 0\n"
    b"\n"
    b"def use_add():\n"
    b"    return add(1, 2)\n"
)
COLLIDE_CALLER_SOURCES = {"arith.py": LIB_BYTES, "caller.py": COLLIDE_USER_BYTES}

# --- uncertainty fixtures (one trigger kind each; provable sites stay the
# same as the clean case: def + import + the use_add call) --------------------

GETATTR_USER_BYTES = USER_BYTES + b'\ndef dyn(obj):\n    return getattr(obj, "add")\n'
ATTR_USER_BYTES = USER_BYTES + b"\ndef dyn(obj):\n    return obj.add()\n"
SHADOW_USER_BYTES = USER_BYTES + b"\ndef shadow(add):\n    return add(0)\n"

GETATTR_SOURCES = {"arith.py": LIB_BYTES, "caller.py": GETATTR_USER_BYTES}
ATTR_SOURCES = {"arith.py": LIB_BYTES, "caller.py": ATTR_USER_BYTES}
SHADOW_SOURCES = {"arith.py": LIB_BYTES, "caller.py": SHADOW_USER_BYTES}

# re-export: pkg/__init__ binds fn via single-dot import; user's ref resolves
# ONE HOP to pkg/mod.py:fn (M3.1). The re-export binding is P2 uncertainty.
REEXPORT_SOURCES = {
    "pkg/__init__.py": b"from .mod import fn\n",
    "pkg/mod.py": PKG_MOD_BYTES,
    "user.py": b"from pkg import fn\n\ndef caller(x):\n    return fn(x)\n",
}

# --- multi-file transaction corpus (def + TWO caller files) -----------------

TX_A_BYTES = b"from lib import add\n\ndef use_a():\n    return add(1, 2)\n"
TX_B_BYTES = (
    b"from lib import add\n"
    b"\n"
    b"def use_b():\n"
    b"    return add(3, 4) + add(5, 6)\n"
)
TX_SOURCES = {"lib.py": LIB_BYTES, "user_a.py": TX_A_BYTES, "user_b.py": TX_B_BYTES}


# --- independent oracles -----------------------------------------------------


def whole_word_sites(source: bytes, name: str) -> list[tuple[int, int]]:
    """Ascending (start, end) of every whole-word occurrence of ``name``.

    Identifier boundaries: not preceded/followed by [A-Za-z0-9_]. Matches
    inside string literals too — clean fixtures simply never put the name
    in a string, so for them this IS the complete rename site set.
    """
    pat = re.compile(rb"(?<![A-Za-z0-9_])" + re.escape(name.encode()) + rb"(?![A-Za-z0-9_])")
    return [(m.start(), m.end()) for m in pat.finditer(source)]


def splice_sites(source: bytes, sites: list, old_name: str, new_name: str) -> bytes:
    """Expected post-image: replace EXACTLY the listed ranges, nothing else.

    Reverse-offset splice so earlier ranges stay valid; asserts every range
    really holds the old identifier (ground-truth sanity, not implementation).
    """
    out = source
    old = old_name.encode()
    for s in sorted(sites, key=lambda s: s["start_byte"], reverse=True):
        sb, eb = s["start_byte"], s["end_byte"]
        assert source[sb:eb] == old, f"site {s} does not hold {old_name!r}"
        out = out[:sb] + new_name.encode() + out[eb:]
    return out


def expected_sources(sources: dict, sites: list, old_name: str, new_name: str) -> dict:
    """Per-file expected post-images for the files that carry sites."""
    by_file: dict[str, list] = {}
    for s in sites:
        by_file.setdefault(s["file"], []).append(s)
    return {
        f: splice_sites(sources[f], ss, old_name, new_name) for f, ss in by_file.items()
    }


def journal_rows(root: Path) -> list[dict]:
    """undo_entries rows (schema pinned by the frozen journal.py) across every
    journal.db under root, insertion order. Read-only sqlite connection —
    never a second Ladybug handle."""
    out = []
    for db in sorted(Path(root).rglob("journal.db")):
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            for r in con.execute(
                "SELECT batch_id, path, pre_revision, post_revision "
                "FROM undo_entries ORDER BY id"
            ):
                out.append(
                    {"batch_id": r[0], "path": r[1], "pre_revision": r[2], "post_revision": r[3]}
                )
        finally:
            con.close()
    return out


def assert_uncertainty_shape(entries: list, sources: dict, old_name: str) -> None:
    """Minimum entry contract: {file, in_symbol, reason, start_byte, end_byte};
    the pointed-at bytes must actually contain the renamed name."""
    assert entries, "uncertainty list must not be empty"
    for u in entries:
        assert {"file", "in_symbol", "reason", "start_byte", "end_byte"} <= set(u)
        assert u["file"] in sources
        assert isinstance(u["reason"], str) and u["reason"]
        assert isinstance(u["start_byte"], int) and isinstance(u["end_byte"], int)
        assert 0 <= u["start_byte"] <= u["end_byte"] <= len(sources[u["file"]])
        assert old_name.encode() in sources[u["file"]][u["start_byte"] : u["end_byte"]]


def disk_sources(repo, sources: dict) -> dict:
    """Current on-disk bytes for the given repo-relative paths."""
    return {f: (repo.root / f).read_bytes() for f in sources}


def site_tuples(sites: list) -> list:
    return [(s["file"], s["start_byte"], s["end_byte"]) for s in sites]


def assert_sites_shape(sites: list, sources: dict, old_name: str) -> None:
    """Site contract: {file, start_byte, end_byte, kind}; ascending order;
    each range holds exactly the old identifier; kinds are the pinned set."""
    assert sites == sorted(sites, key=lambda s: (s["file"], s["start_byte"]))
    for s in sites:
        assert {"file", "start_byte", "end_byte", "kind"} <= set(s)
        assert s["kind"] in ("definition", "use", "import")
        assert sources[s["file"]][s["start_byte"] : s["end_byte"]] == old_name.encode()
