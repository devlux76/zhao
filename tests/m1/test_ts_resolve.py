"""TS resolution contract tests — docs/specs/m1.2.md §4 + §6.

Relative module strings map against the importing file's dir (x.ts, x.tsx,
x/index.ts, x/index.tsx); bare specifiers map repo-root ONLY (node_modules
is never guessed). Rule 0/1/2 semantics carry over from m1.md §3.5.
Zero false positives is the gate; recall >= 90% vs conftest ground truth.

Hermetic: tmp_path repos/stores only; no network.
"""

import hashlib

import pytest

from glyphon.graph import init_schema, open_graph, replace_file, resolve_ref
from glyphon.indexer import index_repo
from glyphon.packs import get_pack
from m1.conftest import rows


def _extract(source: bytes, path: str = "a.ts"):
    pack = get_pack("typescript")
    parse_path = getattr(pack, "parse_path", None)
    tree = parse_path(path, source) if parse_path is not None else pack.parse(source)
    return pack.extract(tree, source)


def _replace(g, path: str, source: bytes):
    symbols, refs, imports = _extract(source, path)
    replace_file(
        g,
        path,
        "typescript",
        hashlib.sha256(source).hexdigest(),
        0,
        symbols,
        refs,
        imports,
        lambda file, ref: resolve_ref(g, file, ref),
    )


def _ref(source: bytes, target: str, in_symbol, path: str = "a.ts"):
    _, refs, _ = _extract(source, path)
    hits = [r for r in refs if r.target_name == target and r.in_symbol == in_symbol]
    assert len(hits) == 1
    return hits[0]


def _resolved(g):
    return {
        tuple(r)
        for r in rows(
            g,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) "
            "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
            "RETURN r.file, r.target_name, enc.name_path, s.file, s.name_path",
        )
    }


def _unresolved(g):
    return {
        tuple(r)
        for r in rows(
            g,
            "MATCH (r:Ref) WHERE r.resolved = false "
            "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
            "RETURN r.file, r.target_name, enc.name_path",
        )
    }


def _mkrepo(tmp_path, name: str, sources: dict):
    root = tmp_path / name
    for rel, data in sources.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return root


def _index(tmp_path, name: str, sources: dict):
    repo = _mkrepo(tmp_path, name, sources)
    g = open_graph(tmp_path / (name + "-store"))
    init_schema(g)
    index_repo(repo, g)
    return g


@pytest.fixture
def graph(store_path):
    g = open_graph(store_path)
    init_schema(g)
    return g


@pytest.fixture
def indexed_ts(tsproj, store_path):
    g = open_graph(store_path)
    init_schema(g)
    index_repo(tsproj, g)
    return g


# --- canonical corpus cases (§6) ---------------------------------------------


def test_relative_import_cross_file(indexed_ts):
    assert ("app.ts", "helper", "main", "util.ts", "helper") in _resolved(indexed_ts)


def test_same_file(indexed_ts):
    assert ("util.ts", "helper", "Calc/double", "util.ts", "helper") in _resolved(indexed_ts)


def test_parameter_shadow_unresolved(graph):
    # canonical app.ts `shadow` only returns its param (no call ref), so the
    # shadow case uses a synthetic call variant (flagged in tester report).
    source = b"function shadow(helper: number) { return helper(1); }\n"
    _replace(graph, "s.ts", source)

    assert resolve_ref(graph, "s.ts", _ref(source, "helper", "shadow", "s.ts")) is None
    assert rows(graph, "MATCH (r:Ref) RETURN r.resolved") == [[False]]


def test_bare_lodash_unresolved(indexed_ts):
    assert ("misc.ts", "lodash", "uses_lodash") in _unresolved(indexed_ts)
    # no repo-resolvable module => no IMPORTS edge invented
    assert rows(
        indexed_ts,
        "MATCH (a:File {path: 'misc.ts'})-[e:IMPORTS]->() RETURN count(e)",
    )[0][0] == 0


def test_ambiguous_same_name_unresolved(indexed_ts):
    assert ("misc.ts", "twin", "caller") in _unresolved(indexed_ts)


def test_attribute_call_never_resolved(indexed_ts):
    assert ("misc.ts", "obj.method", "attr") in _unresolved(indexed_ts)


def test_new_call_not_guessed_cross_file(indexed_ts):
    # `new Calc()` with no Calc import in misc.ts must NOT guess util.ts
    assert ("misc.ts", "Calc", "made") in _unresolved(indexed_ts)


def test_zero_false_positives(indexed_ts, ts_ground_truth):
    assert _resolved(indexed_ts) == {tuple(t) for t in ts_ground_truth["resolvable"]}
    assert rows(
        indexed_ts, "MATCH (r:Ref) WHERE r.resolved = true RETURN count(r)"
    )[0][0] == len(ts_ground_truth["resolvable"])
    assert _unresolved(indexed_ts) == set(ts_ground_truth["unresolved"])


def test_recall(indexed_ts, ts_ground_truth):
    resolved_triples = {(t[0], t[1], t[2]) for t in _resolved(indexed_ts)}
    want = {(t[0], t[1], t[2]) for t in ts_ground_truth["resolvable"]}
    recall = len(want & resolved_triples) / len(want)
    assert recall >= 0.9


def test_corpus_totals(indexed_ts, ts_ground_truth):
    totals = ts_ground_truth["totals"]
    assert rows(indexed_ts, "MATCH (f:File) RETURN count(f)")[0][0] == totals["files"]
    assert rows(indexed_ts, "MATCH (s:Symbol) RETURN count(s)")[0][0] == totals["symbols"]
    assert rows(indexed_ts, "MATCH (r:Ref) RETURN count(r)")[0][0] == totals["refs"]


# --- module -> file mapping (§4) ----------------------------------------------


def test_bare_specifier_maps_repo_root(tmp_path):
    g = _index(
        tmp_path,
        "bare",
        {
            "lib/thing.ts": b"export function thing(): number { return 1; }\n",
            "a.ts": (
                b'import { thing } from "lib/thing";\n'
                b"export function go(): number { return thing(); }\n"
            ),
        },
    )
    assert _resolved(g) == {("a.ts", "thing", "go", "lib/thing.ts", "thing")}


def test_relative_index_dir(tmp_path):
    g = _index(
        tmp_path,
        "idxdir",
        {
            "pkg/index.ts": b"export function helper(x: number): number { return x; }\n",
            "a.ts": (
                b'import { helper } from "./pkg";\n'
                b"export function go(): number { return helper(1); }\n"
            ),
        },
    )
    assert _resolved(g) == {("a.ts", "helper", "go", "pkg/index.ts", "helper")}


def test_relative_parent_dir(tmp_path):
    g = _index(
        tmp_path,
        "parent",
        {
            "util.ts": b"export function helper(x: number): number { return x; }\n",
            "nested/a.ts": (
                b'import { helper } from "../util";\n'
                b"export function go(): number { return helper(1); }\n"
            ),
        },
    )
    assert _resolved(g) == {("nested/a.ts", "helper", "go", "util.ts", "helper")}


def test_node_modules_never_guessed(tmp_path):
    # a lodash package exists on disk under node_modules, but bare specifiers
    # map repo-root only and the walk excludes node_modules: still unresolved.
    g = _index(
        tmp_path,
        "nm",
        {
            "a.ts": (
                b'import lodash from "lodash";\n'
                b"export function go() { return lodash(); }\n"
            ),
            "node_modules/lodash/index.ts": b"export default function lodash() { return 1; }\n",
        },
    )
    assert _resolved(g) == set()
    assert _unresolved(g) == {("a.ts", "lodash", "go")}
    assert rows(g, "MATCH ()-[e:IMPORTS]->() RETURN count(e)")[0][0] == 0