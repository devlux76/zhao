"""indexer.py contract tests — docs/specs/m1-tests.md §6 (m1.md §3.4, I6).

Includes the I6 round-trip property (Hypothesis, derandomized, no database)
checked against an independent live-tree oracle (m1.conftest.live_definitions).
"""

import itertools
import keyword

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from glyphon.graph import init_schema, open_graph
from glyphon.indexer import IndexReport, index_repo, stale_files, walk_repo
from glyphon.packs import get_pack
from m1.conftest import live_definitions, rows

RESERVED = set(keyword.kwlist) | {"match", "case", "type"}
# Per-invocation suffix: Hypothesis replays/shrinks examples with the same
# drawn values, so drawn ids alone cannot name fresh dirs on retry.
_INVOCATION = itertools.count()
IDENT = st.from_regex(r"[a-z][a-z0-9_]{0,7}", fullmatch=True).filter(
    lambda s: s not in RESERVED
)


def _walk_set(repo):
    """walk_repo paths normalized to repo-relative posix strings."""
    out = set()
    for p in walk_repo(repo):
        out.add(p.relative_to(repo).as_posix() if p.is_absolute() else p.as_posix())
    return out


def _extract(source: bytes):
    pack = get_pack("python")
    return pack.extract(pack.parse(source), source)


def test_cold_index(proj, store_path, fixture_sources, ground_truth):
    g = open_graph(store_path)
    init_schema(g)

    report = index_repo(proj, g)

    assert isinstance(report, IndexReport)
    assert report.indexed == 4  # includes the empty pkg/__init__.py
    assert report.skipped == 0
    assert report.removed == 0
    # counts match extraction over the fixture bytes (hand-verified: 9 / 5)
    exp_symbols = sum(len(_extract(src)[0]) for src in fixture_sources.values())
    exp_refs = sum(len(_extract(src)[1]) for src in fixture_sources.values())
    assert report.symbols == exp_symbols == ground_truth["totals"]["symbols"]
    assert report.refs == exp_refs == ground_truth["totals"]["refs"]
    assert report.unresolved == ground_truth["totals"]["unresolved"]


def test_incremental_skip(proj, store_path):
    g = open_graph(store_path)
    init_schema(g)
    index_repo(proj, g)

    report = index_repo(proj, g)

    assert report.indexed == 0
    assert report.skipped == 4
    assert report.removed == 0


def test_change_detection(proj, store_path, fixture_sources):
    g = open_graph(store_path)
    init_schema(g)
    index_repo(proj, g)

    (proj / "app.py").write_bytes(fixture_sources["app.py"] + b"\nhelper(3)\n")
    report = index_repo(proj, g)

    assert report.indexed == 1
    assert report.skipped == 3
    # the new module-level call is stored (app.py now has 4 refs)
    assert rows(
        g, "MATCH (r:Ref) WHERE r.file = 'app.py' RETURN count(r)"
    )[0][0] == 4


def test_deletion(proj, store_path):
    g = open_graph(store_path)
    init_schema(g)
    index_repo(proj, g)

    (proj / "dupe.py").unlink()
    report = index_repo(proj, g)

    assert report.removed == 1
    for query in (
        "MATCH (f:File) WHERE f.path = 'dupe.py' RETURN count(f)",
        "MATCH (s:Symbol) WHERE s.file = 'dupe.py' RETURN count(s)",
        "MATCH (r:Ref) WHERE r.file = 'dupe.py' RETURN count(r)",
    ):
        assert rows(g, query)[0][0] == 0


def test_walk_excludes(proj_nogit):
    (proj_nogit / "__pycache__").mkdir()
    (proj_nogit / "__pycache__" / "x.py").write_bytes(b"x = 1\n")
    (proj_nogit / ".venv").mkdir()
    (proj_nogit / ".venv" / "y.py").write_bytes(b"y = 2\n")

    assert _walk_set(proj_nogit) == {
        "pkg/__init__.py",
        "pkg/core.py",
        "app.py",
        "dupe.py",
    }


def test_walk_non_git(proj, proj_nogit):
    assert _walk_set(proj_nogit) == _walk_set(proj)


def test_stale_detection(proj, store_path, fixture_sources):
    g = open_graph(store_path)
    init_schema(g)
    index_repo(proj, g)
    assert stale_files(proj, g) == []

    (proj / "app.py").write_bytes(fixture_sources["app.py"] + b"\n# touched\n")

    assert stale_files(proj, g) == ["app.py"]


def test_freshness_i6(proj, store_path, fixture_sources):
    g = open_graph(store_path)
    init_schema(g)
    index_repo(proj, g)

    for rel, source in fixture_sources.items():
        stored = {}
        for name_path, start, end, body_start, body_end in rows(
            g,
            "MATCH (s:Symbol) WHERE s.file = $f "
            "RETURN s.name_path, s.start_byte, s.end_byte, s.body_start, s.body_end",
            {"f": rel},
        ):
            stored.setdefault(name_path, []).append((start, end, body_start, body_end))
        stored = {k: sorted(v) for k, v in stored.items()}
        # live reparse of the on-disk bytes, independent oracle
        assert stored == live_definitions((proj / rel).read_bytes())


def test_single_txn_per_file(proj_nogit, store_path, fixture_sources):
    g = open_graph(store_path)
    init_schema(g)
    (proj_nogit / "bad.py").write_bytes(b"def broken(:\nnonexistent()\n")

    report = index_repo(proj_nogit, g)  # must not raise

    assert report.indexed == 5
    # the error file is stored; diagnostics surface via live reparse (§7)
    assert rows(
        g, "MATCH (f:File {path: 'bad.py'}) RETURN count(f)"
    )[0][0] == 1
    # other files unaffected: full symbol sets, no partial writes
    for rel, source in fixture_sources.items():
        expected = sorted(s.name_path for s in _extract(source)[0])
        stored = sorted(
            r[0]
            for r in rows(
                g,
                "MATCH (s:Symbol) WHERE s.file = $f RETURN s.name_path",
                {"f": rel},
            )
        )
        assert stored == expected


# --- I6 round-trip property (B4-lite) --------------------------------------


@st.composite
def module_source(draw):
    """Valid Python modules: one class with methods, functions, nesting,
    optional decorators. All names unique ⇒ name_paths unique."""
    names = draw(st.lists(IDENT, min_size=3, max_size=6, unique=True))
    it = iter(names)
    lines = [f"class {next(it)}:"]
    for _ in range(draw(st.integers(min_value=1, max_value=2))):
        method = next(it)
        if draw(st.booleans()):
            lines.append("    @dec")
        lines.append(f"    def {method}(self, x):")
        lines.append(f"        return x + {draw(st.integers(min_value=0, max_value=9))}")
    lines.append("")
    for name in it:
        if draw(st.booleans()):
            lines.append("@dec")
        lines.append(f"def {name}(x):")
        lines.append(f"    return x + {draw(st.integers(min_value=0, max_value=9))}")
        if draw(st.booleans()):
            try:
                nested = next(it)
            except StopIteration:
                break
            lines.append(f"    def {nested}():")
            lines.append("        pass")
    return ("\n".join(lines) + "\n").encode("utf-8")


@given(source=module_source(), uid=st.uuids())
@settings(
    derandomize=True,
    database=None,
    max_examples=25,
    deadline=None,
    # tmp_path is set up once per test; each example uses its own uid subdir
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_i6_roundtrip_property(tmp_path, source, uid):
    n = next(_INVOCATION)
    repo = tmp_path / f"rt-{uid}-{n}"
    repo.mkdir()
    (repo / "m.py").write_bytes(source)
    g = open_graph(tmp_path / f"rt-store-{uid}-{n}")
    init_schema(g)
    index_repo(repo, g)

    stored = {}
    for name_path, start, end, body_start, body_end in rows(
        g,
        "MATCH (s:Symbol) WHERE s.file = 'm.py' "
        "RETURN s.name_path, s.start_byte, s.end_byte, s.body_start, s.body_end",
    ):
        stored.setdefault(name_path, []).append((start, end, body_start, body_end))
    stored = {k: sorted(v) for k, v in stored.items()}

    assert stored == live_definitions(source)
