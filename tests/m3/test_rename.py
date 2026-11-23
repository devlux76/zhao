"""M3.3 graph-checked rename — preview/apply, collision, revision gate,
negative targets (docs/specs/m3-tests.md §3 rows 1, 3, 8; m3.md §3.3).

Red-first: glyphon.rename does not exist yet; collection fails with
ImportError until M3.3 lands. Ground truth: fixture bytes + independent
oracles (m3.rename_util whole-word scan / reverse-offset splice), never the
implementation. Transaction / rollback / undo-batch / corpus-gate cases:
test_rename_transaction.py (split for the repository's <=500-line rule).

Pinned design (flagged in the tester report):
- preview_rename/apply_rename(repo, path, name_path, new_name, revision=None,
  strict=True) in glyphon.rename; RenamePreview/RenameApply result shapes.
- sites: {file, start_byte, end_byte, kind} — identifier ranges, kinds
  definition/use/import, ascending (file, start_byte). Import sites are the
  SOURCE name of a binding that resolves to the target (aliases stay).
- uncertainty entries: {file, in_symbol, reason, start_byte, end_byte}.
- revision pins the definition file (M2 I3 semantics); additionally ANY
  affected file stale vs the graph refuses stale_revision (conservative).
- strict refusal carries the uncertainty list on preview AND apply;
  non-strict apply carries warnings == preview.uncertainty and edits only
  provable sites (definition + resolved USES + resolving import bindings,
  including one-hop re-export bindings).

Scope-uncertainty policy cases: test_rename_uncertainty.py (split for the
repository's <=500-line rule; test bodies unchanged).
"""

from glyphon.read import outline, status, uses
from glyphon.rename import RenameApply, RenamePreview, apply_rename, preview_rename
from m1.conftest import DUPE_BYTES
from m2.conftest import build_indexed_repo, journal_entries  # noqa: F401 (fixture)
from m3.rename_util import (
    ALIAS_SOURCES,
    ALIAS_USER_BYTES,
    CLEAN_SOURCES,
    COLLIDE_CALLER_SOURCES,
    COLLIDE_DEF_SOURCES,
    METHOD_BYTES,
    METHOD_COLLIDE_BYTES,
    METHOD_SOURCES,
    PACKAGE_SOURCES,
    assert_sites_shape,
    disk_sources as _disk,
    expected_sources,
    journal_rows,
    site_tuples as _tuples,
    splice_sites,
    whole_word_sites,
)
from m3.write_ops_util import _oracle_ranges, _outline_ranges, _sha

STALE = "0" * 64


def _ww_sites(sources, name):
    """Whole-word oracle site list over the given files (ascending)."""
    return [
        {"file": f, "start_byte": sb, "end_byte": eb}
        for f in sorted(sources)
        for sb, eb in whole_word_sites(sources[f], name)
    ]


# --- clean cross-file rename (m3-tests §3 row 1) -----------------------------


def test_clean_preview_lists_all_sites(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(CLEAN_SOURCES)
    pre = _disk(repo, CLEAN_SOURCES)
    # corpus ground truth: the resolved cross-file caller exists pre-rename
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "add")} == {
        ("caller.py", "use_add")
    }

    p = preview_rename(repo, path="arith.py", name_path="add", new_name="triple")

    assert isinstance(p, RenamePreview)
    assert p.ok is True
    assert p.error_code is None
    assert_sites_shape(p.sites, pre, "add")
    # 0 missed / 0 extra: sites == EVERY whole-word occurrence in both files
    # (use_add contains 'add' as a substring and must NOT be a site)
    assert _tuples(p.sites) == _tuples(_ww_sites(pre, "add"))
    assert sum(1 for s in p.sites if s["kind"] == "definition") == 1
    assert p.new_sources == expected_sources(pre, p.sites, "add", "triple")
    assert set(p.new_sources) == set(CLEAN_SOURCES)
    assert p.uncertainty == []
    assert p.diff.strip() and "@@" in p.diff
    assert p.bytes_changed > 0
    assert _disk(repo, CLEAN_SOURCES) == pre  # preview: zero mutation
    assert journal_entries(tmp_path) == 0


def test_clean_apply_updates_def_and_callers(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(CLEAN_SOURCES)
    pre = _disk(repo, CLEAN_SOURCES)
    p = preview_rename(repo, path="arith.py", name_path="add", new_name="triple")
    assert p.ok is True

    res = apply_rename(repo, path="arith.py", name_path="add", new_name="triple")

    assert isinstance(res, RenameApply)
    assert res.applied is True
    assert isinstance(res.batch_id, str) and res.batch_id
    assert res.error_code is None
    expected = expected_sources(pre, p.sites, "add", "triple")
    assert _disk(repo, CLEAN_SOURCES) == expected  # def + caller updated
    assert res.new_revisions == {f: _sha(b) for f, b in expected.items()}
    # ALL affected files reindexed: stored ranges == live oracle of NEW bytes
    for f in expected:
        assert _outline_ranges(repo, f) == _oracle_ranges(expected[f])
    # resolution complete under the new name, empty under the old
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "triple")} == {
        ("caller.py", "use_add")
    }
    assert uses(repo, "add") == []
    assert status(repo)["stale"] == []
    # ONE batch_id, one journal pre-image per affected file
    rows = journal_rows(tmp_path)
    assert len(rows) == len(CLEAN_SOURCES)
    assert {r["path"] for r in rows} == set(CLEAN_SOURCES)
    assert {r["batch_id"] for r in rows} == {res.batch_id}
    for r in rows:
        assert r["pre_revision"] == _sha(pre[r["path"]])
        assert r["post_revision"] == _sha(expected[r["path"]])


def test_clean_preview_is_a_promise(build_indexed_repo):
    repo = build_indexed_repo(CLEAN_SOURCES)
    p = preview_rename(repo, path="arith.py", name_path="add", new_name="triple")
    assert p.ok is True

    res = apply_rename(repo, path="arith.py", name_path="add", new_name="triple")

    assert res.applied is True
    assert res.sites == p.sites
    assert res.diff == p.diff
    assert res.bytes_changed == p.bytes_changed
    assert res.new_revisions == {f: _sha(b) for f, b in p.new_sources.items()}
    for f, b in p.new_sources.items():
        assert (repo.root / f).read_bytes() == b


# --- method rename: scoped name_path, same-file resolved callers -------------


def test_method_rename_updates_scoped_callers(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(METHOD_SOURCES)
    # probed ground truth: quad's two calls resolve to Calc/double (rule 1)
    assert len(uses(repo, "Calc/double")) == 2

    p = preview_rename(repo, path="core.py", name_path="Calc/double", new_name="triple")

    assert p.ok is True
    assert p.uncertainty == []
    assert_sites_shape(p.sites, {"core.py": METHOD_BYTES}, "double")
    assert _tuples(p.sites) == _tuples(_ww_sites({"core.py": METHOD_BYTES}, "double"))

    res = apply_rename(repo, path="core.py", name_path="Calc/double", new_name="triple")

    assert res.applied is True
    expected = splice_sites(METHOD_BYTES, p.sites, "double", "triple")
    assert (repo.root / "core.py").read_bytes() == expected
    assert _outline_ranges(repo, "core.py") == _oracle_ranges(expected)
    assert any(s["name_path"] == "Calc/triple" for s in outline(repo, "core.py"))
    assert len(uses(repo, "Calc/triple")) == 2
    assert uses(repo, "Calc/double") == []
    assert len(journal_rows(tmp_path)) == 1


# --- package-import callers (m3-tests §3 row 8; M3.1 recall dependency) ------


def test_package_import_callers_renamed(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(PACKAGE_SOURCES)
    pre = _disk(repo, PACKAGE_SOURCES)
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "fn")} == {
        ("src/deep/importer.py", "caller")
    }

    p = preview_rename(repo, path="src/pkg/mod.py", name_path="fn", new_name="increment")

    assert p.ok is True
    assert p.uncertainty == []
    affected = {"src/pkg/mod.py": pre["src/pkg/mod.py"],
                "src/deep/importer.py": pre["src/deep/importer.py"]}
    assert _tuples(p.sites) == _tuples(_ww_sites(affected, "fn"))

    res = apply_rename(repo, path="src/pkg/mod.py", name_path="fn", new_name="increment")

    assert res.applied is True
    expected = expected_sources(pre, p.sites, "fn", "increment")
    assert set(expected) == set(affected)
    assert _disk(repo, PACKAGE_SOURCES) == expected | {"src/pkg/__init__.py": b""}
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "increment")} == {
        ("src/deep/importer.py", "caller")
    }
    assert uses(repo, "fn") == []
    assert len(journal_rows(tmp_path)) == 2


# --- aliased import: source name renamed, alias + alias call sites stay ------


def test_aliased_import_renames_source_not_alias(build_indexed_repo):
    repo = build_indexed_repo(ALIAS_SOURCES)
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "add")} == {
        ("caller.py", "use")
    }

    p = preview_rename(repo, path="arith.py", name_path="add", new_name="triple")

    assert p.ok is True
    assert p.uncertainty == []
    # exactly the def name + the import SOURCE name (offsets hand-verified)
    assert _tuples(p.sites) == [("arith.py", 4, 7), ("caller.py", 18, 21)]

    res = apply_rename(repo, path="arith.py", name_path="add", new_name="triple")

    assert res.applied is True
    assert (repo.root / "caller.py").read_bytes() == ALIAS_USER_BYTES.replace(
        b"import add as plus", b"import triple as plus"
    )
    # the alias binding still resolves to the renamed symbol after reindex
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "triple")} == {
        ("caller.py", "use")
    }
    assert uses(repo, "add") == []


# --- collision (m3-tests §3 row 3) -------------------------------------------


def test_collision_in_definition_scope(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(COLLIDE_DEF_SOURCES)
    pre = _disk(repo, COLLIDE_DEF_SOURCES)

    p = preview_rename(repo, path="arith.py", name_path="add", new_name="sub")
    a = apply_rename(repo, path="arith.py", name_path="add", new_name="sub")

    assert p.ok is False
    assert p.error_code == "collision"
    assert a.applied is False
    assert a.error_code == "collision"
    assert _disk(repo, COLLIDE_DEF_SOURCES) == pre
    assert journal_entries(tmp_path) == 0


def test_collision_in_caller_scope(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(COLLIDE_CALLER_SOURCES)
    pre = _disk(repo, COLLIDE_CALLER_SOURCES)
    # caller.py binds `mul` at module scope: the renamed import would collide
    assert any(s["name_path"] == "mul" for s in outline(repo, "caller.py"))

    p = preview_rename(repo, path="arith.py", name_path="add", new_name="mul")
    a = apply_rename(repo, path="arith.py", name_path="add", new_name="mul")

    assert p.ok is False
    assert p.error_code == "collision"
    assert a.applied is False
    assert a.error_code == "collision"
    assert _disk(repo, COLLIDE_CALLER_SOURCES) == pre
    assert journal_entries(tmp_path) == 0


def test_method_scope_collision_and_other_scope(build_indexed_repo):
    repo = build_indexed_repo({"core.py": METHOD_COLLIDE_BYTES})
    pre = (repo.root / "core.py").read_bytes()

    # Calc/quad exists at the SAME (class) scope => collision
    p = preview_rename(repo, path="core.py", name_path="Calc/double", new_name="quad")
    assert p.ok is False
    assert p.error_code == "collision"

    # module-level `triple` is a DIFFERENT scope => no collision (M3.2 rule)
    p2 = preview_rename(repo, path="core.py", name_path="Calc/double", new_name="triple")
    assert p2.ok is True
    assert (repo.root / "core.py").read_bytes() == pre


# --- revision gate (I3) + negative targets -----------------------------------


def test_revision_gate_stale_pin(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(CLEAN_SOURCES)
    pre = _disk(repo, CLEAN_SOURCES)

    p = preview_rename(repo, path="arith.py", name_path="add", new_name="triple", revision=STALE)
    a = apply_rename(repo, path="arith.py", name_path="add", new_name="triple", revision=STALE)

    assert p.ok is False
    assert p.error_code == "stale_revision"
    assert p.candidates
    assert any(c["path"] == "arith.py" and c["name_path"] == "add" for c in p.candidates)
    assert a.applied is False
    assert a.error_code == "stale_revision"
    assert _disk(repo, CLEAN_SOURCES) == pre
    assert journal_entries(tmp_path) == 0


def test_stale_affected_file_refuses(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(CLEAN_SOURCES)
    pre = _disk(repo, CLEAN_SOURCES)
    late = pre["caller.py"] + b"# late edit\n"
    (repo.root / "caller.py").write_bytes(late)  # changed since the index

    p = preview_rename(repo, path="arith.py", name_path="add", new_name="triple")
    a = apply_rename(repo, path="arith.py", name_path="add", new_name="triple")

    assert p.ok is False
    assert p.error_code == "stale_revision"  # conservative: no torn splices
    assert a.applied is False
    assert a.error_code == "stale_revision"
    assert (repo.root / "caller.py").read_bytes() == late
    assert (repo.root / "arith.py").read_bytes() == pre["arith.py"]
    assert journal_entries(tmp_path) == 0


def test_unknown_target_refuses(build_indexed_repo):
    repo = build_indexed_repo(CLEAN_SOURCES)
    pre = _disk(repo, CLEAN_SOURCES)

    p = preview_rename(repo, path="arith.py", name_path="ghost", new_name="triple")

    assert p.ok is False
    assert p.error_code == "unknown_target"
    assert _disk(repo, CLEAN_SOURCES) == pre


def test_ambiguous_target_candidates(build_indexed_repo):
    repo = build_indexed_repo({"dupe.py": DUPE_BYTES})
    pre = (repo.root / "dupe.py").read_bytes()

    p = preview_rename(repo, path="dupe.py", name_path="twin", new_name="solo")

    assert p.ok is False
    assert p.error_code == "ambiguous_target"  # I2: never silently pick
    assert len(p.candidates) >= 2
    for c in p.candidates:
        assert c["path"] == "dupe.py"
        assert c["name_path"] == "twin"
        assert len(c["range"]) == 2 and c["range"][0] < c["range"][1]
    assert (repo.root / "dupe.py").read_bytes() == pre


def test_unindexed_file_refuses(build_indexed_repo):
    repo = build_indexed_repo(CLEAN_SOURCES)

    p = preview_rename(repo, path="ghost.py", name_path="add", new_name="triple")

    assert p.ok is False
    assert p.error_code == "unindexed_file"


def test_invalid_new_name_syntax_rejected(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(CLEAN_SOURCES)
    pre = _disk(repo, CLEAN_SOURCES)

    # a keyword is not an identifier: the I5 whole-file validate gate refuses
    p = preview_rename(repo, path="arith.py", name_path="add", new_name="class")
    a = apply_rename(repo, path="arith.py", name_path="add", new_name="class")

    assert p.ok is False
    assert p.error_code == "syntax_rejected"
    assert a.applied is False
    assert a.error_code == "syntax_rejected"
    assert _disk(repo, CLEAN_SOURCES) == pre
    assert journal_entries(tmp_path) == 0
