"""Pack conformance suite (language-abstraction.md §3, bug 3f80bdc sprint a).

Proves the LanguagePack resolution contract generalizes across Python and TS
by running a COMMON scenario set through each pack and asserting the shared
invariants: zero false positives, resolved⇔USES, and bulk==incremental. The
language-specific behavior (candidate generation + the import/re-export hop)
lives behind the pack; the core rule engine is language-neutral, so the same
scenario semantics must hold for every pack.

Scenarios (per pack): local shadow, import binding, re-export hop, ambiguous
multi-candidate refusal, and unsupported language. Reuses the M3 hermetic
builders (``build_indexed``, one Ladybug handle per store) and observation
helpers (``resolved_refs``, ``assert_resolution_invariants``).
"""

import pytest

from glyphon.graph import _rows, init_schema, open_graph, resolve_ref
from glyphon.indexer import _index_per_file, _walk_stats, index_repo
from glyphon.packs import Analysis, ExtractedRef, get_pack, pack_for_path

from m1.conftest import _write_proj
from m3.conftest import assert_resolution_invariants, resolved_refs

# --- common scenario set, per pack -----------------------------------------
# Each scenario: (sources, expected resolved set). The expected set uses the
# resolved_refs shape (ref_file, target_name, target_file, target_name_path);
# an EMPTY set means every ref must stay unresolved (zero-FP refusal).


def _scenarios(lang: str) -> dict:
    if lang == "python":
        return {
            "import_binding": (
                {
                    "core.py": b"def helper(x):\n    return x + 1\n",
                    "app.py": (
                        b"from core import helper\n"
                        b"\n"
                        b"def caller(x):\n"
                        b"    return helper(x)\n"
                    ),
                },
                {("app.py", "helper", "core.py", "helper")},
            ),
            "local_shadow": (
                {
                    "core.py": b"def helper(x):\n    return x + 1\n",
                    "app.py": (
                        b"from core import helper\n"
                        b"\n"
                        b"def shadow(helper):\n"
                        b"    return helper(2)\n"
                    ),
                },
                set(),  # param shadow wins over the visible import (rule 0a)
            ),
            "reexport_hop": (
                {
                    "pkg/__init__.py": b"from .core import helper\n",
                    "pkg/core.py": b"def helper(x):\n    return x + 1\n",
                    "app.py": (
                        b"from pkg import helper\n"
                        b"\n"
                        b"def caller(x):\n"
                        b"    return helper(x)\n"
                    ),
                },
                {("app.py", "helper", "pkg/core.py", "helper")},
            ),
            "ambiguous_refusal": (
                {
                    "dupe.py": (
                        b"def twin():\n    return 1\n"
                        b"\n"
                        b"def twin():\n    return 2\n"
                        b"\n"
                        b"def caller():\n"
                        b"    return twin()\n"
                    ),
                },
                set(),  # two module-level defs ⇒ refuse (rule 0c / rule 1)
            ),
        }
    return {
        "import_binding": (
            {
                "util.ts": b"export function helper(x: number): number { return x + 1; }\n",
                "app.ts": (
                    b'import { helper } from "./util";\n'
                    b"export function caller(x: number): number { return helper(x); }\n"
                ),
            },
            {("app.ts", "helper", "util.ts", "helper")},
        ),
        "local_shadow": (
            {
                "util.ts": b"export function helper(x: number): number { return x + 1; }\n",
                "app.ts": (
                    b'import { helper } from "./util";\n'
                    b"export function shadow(helper: number) { return helper(2); }\n"
                ),
            },
            set(),  # param shadow wins over the visible import (rule 0a)
        ),
        "reexport_hop": (
            {
                "util.ts": b"export function helper(x: number): number { return x + 1; }\n",
                "barrel.ts": b'export { helper } from "./util";\n',
                "app.ts": (
                    b'import { helper } from "./barrel";\n'
                    b"export function caller(x: number): number { return helper(x); }\n"
                ),
            },
            {("app.ts", "helper", "util.ts", "helper")},
        ),
        "ambiguous_refusal": (
            {
                "dupe.ts": (
                    b"export function twin() { return 1; }\n"
                    b"export function twin() { return 2; }\n"
                    b"export function caller() { return twin(); }\n"
                ),
            },
            set(),  # two module-level defs ⇒ refuse (rule 0c / rule 1)
        ),
    }


_SCENARIO_NAMES = ["import_binding", "local_shadow", "reexport_hop", "ambiguous_refusal"]


@pytest.mark.parametrize("lang", ["python", "typescript"])
@pytest.mark.parametrize("scenario", _SCENARIO_NAMES)
def test_pack_scenario_shared_invariants(build_indexed, lang, scenario):
    """Every pack obeys the same scenario semantics + zero-FP / resolved⇔USES."""
    sources, expected = _scenarios(lang)[scenario]
    ns = build_indexed(sources, name=f"conf-{lang}-{scenario}")
    assert_resolution_invariants(ns.g)  # resolved⇔USES; every USES lands on a Symbol
    assert resolved_refs(ns.g) == expected  # zero-FP: exactly the expected resolutions
    if not expected:
        # refusal scenarios keep the ref (unresolved), never drop it
        assert _rows(ns.g, "MATCH (r:Ref) RETURN count(r)")[0][0] >= 1
        assert _rows(ns.g, "MATCH (r:Ref) WHERE r.resolved = true RETURN count(r)")[0][0] == 0


@pytest.mark.parametrize("lang", ["python", "typescript"])
@pytest.mark.parametrize("scenario", ["import_binding", "reexport_hop"])
def test_pack_bulk_equals_incremental(tmp_path, lang, scenario):
    """The cold (bulk COPY) and per-file paths resolve identically through the
    shared rule engine (m1.4 §2.1 shape identity), for each pack."""
    sources, expected = _scenarios(lang)[scenario]
    tag = f"{lang}-{scenario}"

    repo_c = tmp_path / f"bulk-{tag}"
    _write_proj(repo_c, sources)
    gc = open_graph(tmp_path / f"bulk-{tag}-store")
    init_schema(gc)
    index_repo(repo_c, gc)  # empty graph ⇒ bulk cold path

    repo_i = tmp_path / f"inc-{tag}"
    _write_proj(repo_i, sources)
    gi = open_graph(tmp_path / f"inc-{tag}-store")
    init_schema(gi)
    _index_per_file(repo_i, gi, _walk_stats(repo_i), {})

    assert resolved_refs(gc) == resolved_refs(gi) == expected
    assert_resolution_invariants(gc)
    assert_resolution_invariants(gi)


# --- direct contract checks -------------------------------------------------


@pytest.mark.parametrize("lang", ["python", "typescript"])
def test_pack_analyze_returns_uniform_analysis(lang):
    pack = get_pack(lang)
    src = (
        b"def helper(x):\n    return x\n"
        if lang == "python"
        else b"export function helper(x: number) { return x; }\n"
    )
    a = pack.analyze(pack.parse(src))
    assert isinstance(a, Analysis)
    assert a.bindings is not None
    assert isinstance(a.import_sites, list)
    if lang == "python":
        assert a.exports is None
    else:
        assert a.exports is not None and "helper" in a.exports.named


@pytest.mark.parametrize("lang", ["python", "typescript"])
def test_pack_module_candidates_generation(lang):
    pack = get_pack(lang)
    if lang == "python":
        assert pack.module_candidates("app.py", "core") == ["core.py", "core/__init__.py"]
        assert pack.module_candidates("pkg/mod.py", ".sib") == ["pkg/sib.py", "pkg/sib/__init__.py"]
        assert pack.module_candidates("app.py", "..up") == []  # multi-dot never maps
    else:
        assert pack.module_candidates("app.ts", "./util") == [
            "util.ts", "util.tsx", "util/index.ts", "util/index.tsx",
        ]
        assert pack.module_candidates("sub/app.ts", "../util") == [
            "util.ts", "util.tsx", "util/index.ts", "util/index.tsx",
        ]


def test_pack_map_module_selection_rules():
    """Python selects exactly-one-present (refuses ambiguity); TS keeps the
    frozen first-present rule. Both take the core presence probe as a callback."""
    py = get_pack("python")
    assert py.map_module("app.py", "core", lambda c: c == "core.py") == "core.py"
    # two present candidates ⇒ exactly-one refuses (zero-FP)
    assert py.map_module("app.py", "core", lambda c: c in ("core.py", "core/__init__.py")) is None

    ts = get_pack("typescript")
    # first-present even when several candidates exist (frozen m1.2 behavior)
    assert ts.map_module("app.ts", "./util", lambda c: c in ("util.ts", "util.tsx")) == "util.ts"
    assert ts.map_module("app.ts", "./util", lambda c: False) is None


def test_unsupported_language_not_indexed(build_indexed):
    assert pack_for_path("x.go") is None
    assert pack_for_path("x.rb") is None
    assert pack_for_path("x.js") is None
    ns = build_indexed(
        {"a.go": b"package main\n", "b.rb": b"puts 1\n", "c.js": b"function f(){}\n"},
        name="conf-unsupported",
    )
    assert ns.report.indexed == 0
    assert _rows(ns.g, "MATCH (f:File) RETURN count(f)")[0][0] == 0


def test_unsupported_stored_lang_resolves_none(tmp_path):
    """pack_for_path/registry None ⇒ resolution None (explicit, unchanged)."""
    g = open_graph(tmp_path / "conf-unsupported-store")
    init_schema(g)
    g.conn.execute(
        "MERGE (f:File {path:'x.go'}) SET f.lang='go', f.sha256='d', "
        "f.mtime_ns=0, f.size=0, f.indexed_at=0"
    )
    ref = ExtractedRef("main", "call", 0, 4, None)
    assert resolve_ref(g, "x.go", ref) is None
