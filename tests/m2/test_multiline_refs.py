"""Regression tests for bug e82ec42 — cold bulk index fails on multiline refs.

Attribute/member chains spanning lines were extracted with RAW node text
(newlines + indentation). bulk._copy_load stages Ref.target_name into CSV
for ladybug COPY, whose parallel reader rejects quoted newlines
("Quoted newlines are not supported in parallel CSV reader"), so cold
indexing died while the incremental per-file path (no CSV) worked.

The fix canonicalizes target names AT THE PACK LEVEL: every whitespace
run collapses to one space, so bulk and incremental store IDENTICAL
single-line, layout-independent names (B4 shape identity preserved) and
resolution semantics are unchanged — dotted targets stay dotted, and
resolve.py rejects "." targets by design (zero false positives).

Hermetic: synthetic repos/stores under tmp_path only; the real-world case
clones this repo into tmp (git clone --no-hardlinks; the live worktree is
never mutated). Frozen suites are untouched; this file only ADDS cases.
"""

import subprocess
from pathlib import Path

import pytest

from zhao.graph import init_schema, open_graph
from zhao.indexer import _index_per_file, _walk_stats, index_repo

# --- synthetic fixture: multiline attribute chain + parenthesized import ----
# app.py mirrors src/zhao/journal.py's undo_last shape (object call spanning
# lines, .fetchone() on a later line); chain.ts is the TypeScript analogue
# (member_expression across lines). The parenthesized from-import exercises
# rule 2 through a multiline import statement.

CORE_BYTES = b"def helper(x):\n    return x + 1\n"

APP_BYTES = (
    b"from pkg.core import (\n"
    b"    helper,\n"
    b")\n"
    b"\n"
    b"def fetch(j, path):\n"
    b"    row = j.conn.execute(\n"
    b'        "SELECT id FROM t WHERE path = ?",\n'
    b"        (path,),\n"
    b"    ).fetchone()\n"
    b"    return row\n"
    b"\n"
    b"def double(x):\n"
    b"    return x * 2\n"
    b"\n"
    b"def plain():\n"
    b"    return double(1)\n"
    b"\n"
    b"def via_import():\n"
    b"    return helper(2)\n"
)

CHAIN_TS_BYTES = (
    b"export function localFn(): number { return 1; }\n"
    b"export function plain2(): number { return localFn(); }\n"
    b"export function run(obj: any) {\n"
    b"    return obj\n"
    b"        .method(1)\n"
    b"        .other();\n"
    b"}\n"
)

MULTILINE_SOURCES = {
    "pkg/core.py": CORE_BYTES,
    "app.py": APP_BYTES,
    "chain.ts": CHAIN_TS_BYTES,
}

# Hand-derived canonical targets (" ".join(raw_node_text.split())):
APP_CHAIN_CANON = 'j.conn.execute( "SELECT id FROM t WHERE path = ?", (path,), ).fetchone'
TS_CHAIN_CANON = "obj .method(1) .other"

# Hand-verified totals: 3 files; symbols helper, fetch, double, plain,
# via_import, localFn, plain2, run = 8; refs app 4 + chain 3 = 7;
# resolved: double (same-file), helper (rule 2), localFn (same-file) = 3.
TOTALS = {"files": 3, "symbols": 8, "refs": 7, "resolved": 3, "unresolved": 4}


def _write_repo(root, sources=MULTILINE_SOURCES):
    for rel, data in sources.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return root


def _open(store_path):
    g = open_graph(store_path)
    init_schema(g)
    return g


def rows(g, query, params=None):
    result = g.conn.execute(query, params or {})
    out = []
    while result.has_next():
        out.append(result.get_next())
    return out


def _dump(g):
    """Full deterministic graph content (timestamps excluded: wall-clock).
    Same shape-identity observation as m1.test_m14._dump / eval/b5 shape_gate."""
    return {
        "files": sorted(
            rows(g, "MATCH (f:File) RETURN f.path, f.lang, f.sha256, f.mtime_ns, f.size")
        ),
        "symbols": sorted(
            rows(
                g,
                "MATCH (s:Symbol) RETURN s.id, s.file, s.name_path, s.kind, "
                "s.start_byte, s.end_byte, s.body_start, s.body_end, s.sig_hash",
            )
        ),
        "refs": sorted(
            rows(
                g,
                "MATCH (r:Ref) RETURN r.id, r.file, r.target_name, r.kind, "
                "r.start_byte, r.end_byte, r.resolved",
            )
        ),
        "defines": sorted(
            rows(g, "MATCH (f:File)-[:DEFINES]->(s:Symbol) RETURN f.path, s.id")
        ),
        "in_symbol": sorted(
            rows(g, "MATCH (r:Ref)-[:IN_SYMBOL]->(s:Symbol) RETURN r.id, s.id")
        ),
        "uses": sorted(rows(g, "MATCH (r:Ref)-[:USES]->(s:Symbol) RETURN r.id, s.id")),
        "imports": sorted(
            rows(g, "MATCH (a:File)-[:IMPORTS]->(b:File) RETURN a.path, b.path")
        ),
    }


@pytest.mark.parametrize(
    ("call", "target"),
    [
        (
            b'c.execute("SELECT id FROM memory WHERE text = ?", (mem,)).fetchone()',
            'c.execute("SELECT id FROM memory WHERE text = ?", (mem,)).fetchone',
        ),
        (b"c.execute(a,b).fetchone()", "c.execute(a,b).fetchone"),
        (b"c.execute(\n        a\n    ).fetchone()", "c.execute( a ).fetchone"),
    ],
    ids=["double-quote", "comma", "newline"],
)
def test_bulk_csv_preserves_ref_target(tmp_path, call, target):
    # Put the edge case beyond Ladybug's default 256-line CSV dialect sample.
    source = b"plain()\n" * 300 + b"def fetch(c, a, b, mem):\n    return " + call + b"\n"
    repo = _write_repo(tmp_path / "repo", {"app.py": source})
    per_file = _open(tmp_path / "per-file")
    _index_per_file(repo, per_file, _walk_stats(repo), {})
    assert rows(
        per_file, "MATCH (r:Ref) WHERE r.target_name = $target RETURN r.resolved",
        {"target": target},
    ) == [[False]]

    cold = _open(tmp_path / "cold")
    index_repo(repo, cold)
    assert _dump(cold) == _dump(per_file)


# --- 1. cold bulk index must SUCCEED (red: the CSV RuntimeError) -------------


def test_cold_bulk_index_multiline_refs(tmp_path):
    repo = _write_repo(tmp_path / "repo")
    g = _open(tmp_path / "bulk-store")
    report = index_repo(repo, g)  # empty graph => bulk COPY cold path
    assert report.indexed == TOTALS["files"]
    assert report.symbols == TOTALS["symbols"]
    assert report.refs == TOTALS["refs"]
    assert report.unresolved == TOTALS["unresolved"]


# --- 2. stored target_name is canonical single-line --------------------------


def test_stored_target_names_are_canonical(tmp_path):
    repo = _write_repo(tmp_path / "repo")
    g = _open(tmp_path / "store")
    index_repo(repo, g)
    refs = rows(g, "MATCH (r:Ref) RETURN r.file, r.target_name")
    assert len(refs) == TOTALS["refs"]
    for _f, tn in refs:
        assert "\n" not in tn and "\r" not in tn
        assert tn == " ".join(tn.split())  # whitespace runs collapsed
    app = sorted(tn for f, tn in refs if f == "app.py")
    assert app == sorted([APP_CHAIN_CANON, "j.conn.execute", "double", "helper"])
    ts = sorted(tn for f, tn in refs if f == "chain.ts")
    assert ts == sorted([TS_CHAIN_CANON, "obj .method", "localFn"])


# --- 3. bulk vs incremental SHAPE IDENTITY on the multiline repo -------------


def test_bulk_incremental_shape_identity_multiline(tmp_path):
    repo = _write_repo(tmp_path / "repo")
    ga = _open(tmp_path / "bulk")
    ra = index_repo(repo, ga)  # empty => bulk
    gb = _open(tmp_path / "perfile")
    rb = _index_per_file(repo, gb, _walk_stats(repo), {})  # transactional path
    assert (ra.indexed, ra.symbols, ra.refs, ra.unresolved) == (
        rb.indexed, rb.symbols, rb.refs, rb.unresolved
    )
    assert _dump(ga) == _dump(gb)
    # resolution invariants on BOTH stores (resolved flag <=> USES edge)
    for g in (ga, gb):
        resolved = {r[0] for r in rows(g, "MATCH (r:Ref) WHERE r.resolved = true RETURN r.id")}
        with_uses = {
            r[0] for r in rows(g, "MATCH (r:Ref)-[:USES]->() RETURN DISTINCT r.id")
        }
        assert resolved == with_uses
        assert len(resolved) == TOTALS["resolved"]


# --- 4. resolution semantics unchanged ---------------------------------------


def test_resolution_semantics_unchanged(tmp_path):
    repo = _write_repo(tmp_path / "repo")
    g = _open(tmp_path / "store")
    index_repo(repo, g)
    # every attribute call (incl. the multiline chains) stays unresolved,
    # with ZERO USES edges — canonicalization must not create false positives
    attr = rows(
        g,
        "MATCH (r:Ref) WHERE r.kind = 'attribute_call' "
        "RETURN r.id, r.target_name, r.resolved",
    )
    assert len(attr) == TOTALS["unresolved"]
    for rid, tn, resolved in attr:
        assert "." in tn
        assert resolved is False
        assert rows(
            g, "MATCH (r:Ref {id: $rid})-[:USES]->() RETURN count(*)", {"rid": rid}
        ) == [[0]]
    # same-file plain call still resolves (rule 1)
    assert rows(
        g,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) "
        "WHERE r.file = 'app.py' AND r.target_name = 'double' "
        "RETURN s.file, s.name_path",
    ) == [["app.py", "double"]]
    # the multiline parenthesized from-import still feeds rule 2
    assert rows(
        g,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) "
        "WHERE r.file = 'app.py' AND r.target_name = 'helper' "
        "RETURN s.file, s.name_path",
    ) == [["pkg/core.py", "helper"]]
    # TS same-file plain call still resolves
    assert rows(
        g,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) "
        "WHERE r.file = 'chain.ts' AND r.target_name = 'localFn' "
        "RETURN s.file, s.name_path",
    ) == [["chain.ts", "localFn"]]
    # IMPORTS edge through the multiline import statement is intact
    assert rows(
        g, "MATCH (a:File)-[:IMPORTS]->(b:File) RETURN a.path, b.path"
    ) == [["app.py", "pkg/core.py"]]


# --- 5. real-world repro: cold-index a CLONE of this repo --------------------

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_real_repo_cold_clone_index(tmp_path):
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "--quiet", "--no-hardlinks", str(REPO_ROOT), str(clone)],
        check=True,
        capture_output=True,
    )
    g = _open(tmp_path / "store")
    report = index_repo(clone, g)  # must complete without the CSV RuntimeError
    assert report.indexed > 0
    targets = [tn for (tn,) in rows(g, "MATCH (r:Ref) RETURN r.target_name")]
    assert targets
    # every stored name is single-line canonical ...
    assert all("\n" not in t and "\r" not in t for t in targets)
    assert all(t == " ".join(t.split()) for t in targets)
    # ... and the regression case itself was exercised: journal.py's
    # multiline execute(...).fetchone() chains are tracked at HEAD.
    assert any(".fetchone" in t for t in targets)
