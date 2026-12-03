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

from zhao.graph import _rows, init_schema, open_graph, resolve_ref
from zhao.indexer import _index_per_file, _walk_stats, index_repo
from zhao.packs import Analysis, ExtractedRef, get_pack, pack_for_path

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
    if lang == "go":
        # Go has no re-export hop; the shared scenarios here are import
        # binding, local shadow, ambiguous refusal + an unmappable import.
        # Qualified calls are stored as qualifier__Func (dot-free; the core
        # rule engine refuses dotted names).
        helper = b"package helper\n\nfunc Double(x int) int { return x * 2 }\n"
        return {
            "import_binding": (
                {
                    "helper/helper.go": helper,
                    "app.go": (
                        b"package main\n\n"
                        b'import "example.com/proj/helper"\n\n'
                        b"func caller(x int) int { return helper.Double(x) }\n"
                    ),
                },
                {("app.go", "helper__Double", "helper/helper.go", "Double")},
            ),
            "local_shadow": (
                {
                    "helper/helper.go": helper,
                    "app.go": (
                        b"package main\n\n"
                        b'import "example.com/proj/helper"\n\n'
                        b"func shadow(helper func(int) int) int { return helper(1) }\n"
                    ),
                },
                set(),  # parameter shadow wins over the import (rule 0a)
            ),
            "ambiguous_refusal": (
                {
                    "dupe.go": b"package dupe\n\nfunc Twin() int { return 1 }\n",
                    "dupe/dupe.go": b"package dupe\n\nfunc Twin() int { return 2 }\n",
                    "app.go": (
                        b"package main\n\n"
                        b'import d "example.com/proj/dupe"\n\n'
                        b"func caller() int { return d.Twin() }\n"
                    ),
                },
                set(),  # two present module candidates => exactly-one refuses
            ),
            "unsupported_import": (
                {
                    "app.go": (
                        b"package main\n\n"
                        b'import "fmt"\n\n'
                        b"func caller(x int) string { return fmt.Sprint(x) }\n"
                    ),
                },
                set(),  # single-segment stdlib import: unmappable (zero-FP)
            ),
        }
    if lang == "elixir":
        # Elixir scenarios (bug f6fc93e): qualified calls are stored dot-free
        # (qualifier__fun/arity) with a per-call virtual import site (Go pack
        # precedent); no re-export hop. default_arity: a call of arity k
        # resolves to the declared name/N when positions k+1..N all default.
        # Clause heads are refs, so each scenario's expected set includes them.
        helper = b"defmodule Helper do\n  def double(x), do: x * 2\nend\n"
        return {
            "import_binding": (
                {
                    "helper.ex": helper,
                    "app.ex": (
                        b"defmodule App do\n"
                        b"  alias Helper\n"
                        b"\n"
                        b"  def caller(x), do: Helper.double(x)\n"
                        b"end\n"
                    ),
                },
                {("app.ex", "Helper__double/1", "helper.ex", "Helper/double/1"),
                 ("app.ex", "App/caller/1", "app.ex", "App/caller/1"),
                 ("helper.ex", "Helper/double/1", "helper.ex", "Helper/double/1"),
                 ("app.ex", "mod:Helper", "helper.ex", "Helper")},  # module ref
            ),
            "default_arity": (
                {
                    "helper.ex": (
                        b"defmodule Helper do\n"
                        b"  def triple(x, y \\\\ 3), do: x * y\n"
                        b"end\n"
                    ),
                    "app.ex": (
                        b"defmodule App do\n"
                        b"  alias Helper\n"
                        b"\n"
                        b"  def caller(x), do: Helper.triple(x)\n"
                        b"end\n"
                    ),
                },
                {("app.ex", "Helper__triple/1", "helper.ex", "Helper/triple/2"),
                 ("app.ex", "App/caller/1", "app.ex", "App/caller/1"),
                 ("helper.ex", "Helper/triple/2", "helper.ex", "Helper/triple/2"),
                 ("app.ex", "mod:Helper", "helper.ex", "Helper")},  # module ref
            ),
            "arity_refusal": (
                {
                    "helper.ex": (
                        b"defmodule Helper do\n"
                        b"  def triple(x, y), do: x * y\n"
                        b"end\n"
                    ),
                    "app.ex": (
                        b"defmodule App do\n"
                        b"  alias Helper\n"
                        b"\n"
                        b"  def caller(x), do: Helper.triple(x)\n"
                        b"end\n"
                    ),
                },
                # call arity 1 != declared arity 2 and no default: refuse.
                {("app.ex", "App/caller/1", "app.ex", "App/caller/1"),
                 ("helper.ex", "Helper/triple/2", "helper.ex", "Helper/triple/2"),
                 ("app.ex", "mod:Helper", "helper.ex", "Helper")},  # module ref
            ),
            "ambiguous_refusal": (
                {
                    "helper.ex": helper,
                    "other_helper.ex": (
                        b"defmodule Other.Helper do\n"
                        b"  def double(x), do: x - 1\n"
                        b"end\n"
                    ),
                    "app.ex": (
                        b"defmodule App do\n"
                        b"  alias Helper\n"
                        b"  alias Other.Helper\n"
                        b"\n"
                        b"  def caller(x), do: Helper.double(x)\n"
                        b"end\n"
                    ),
                },
                # the short name Helper binds TWO different modules: every
                # Helper-qualified call refuses (zero-FP); heads resolve. The
                # directive ARGUMENTS name absolute modules (bug 2504510):
                # alias Helper refs Helper; Other.Helper has no conventional
                # candidate (other/helper.ex absent) but IS indexed from
                # other_helper.ex, so its head and the alias ref resolve
                # (bug 9fae8d0).
                {("app.ex", "App/caller/1", "app.ex", "App/caller/1"),
                 ("helper.ex", "Helper/double/1", "helper.ex", "Helper/double/1"),
                 ("app.ex", "mod:Helper", "helper.ex", "Helper"),
                 ("other_helper.ex", "Other__Helper/double/1",
                  "other_helper.ex", "Other.Helper/double/1"),
                 ("app.ex", "mod:Other__Helper", "other_helper.ex",
                  "Other.Helper")},
            ),
            "unsupported_import": (
                {
                    "app.ex": (
                        b"defmodule App do\n"
                        b"  def caller(x), do: GenServer.start_link(x)\n"
                        b"end\n"
                    ),
                },
                # external top-level module, no present candidate: unmappable
                # -> kind external_call (bug 5f38e6d), the external bucket
                {("app.ex", "App/caller/1", "app.ex", "App/caller/1")},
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


_PY_TS_SCENARIOS = ["import_binding", "local_shadow", "reexport_hop", "ambiguous_refusal"]
_GO_SCENARIOS = ["import_binding", "local_shadow", "ambiguous_refusal", "unsupported_import"]
_ELIXIR_SCENARIOS = [
    "import_binding", "default_arity", "arity_refusal",
    "ambiguous_refusal", "unsupported_import",
]
_LANG_SCENARIOS = (
    [(lang, s) for lang in ("python", "typescript") for s in _PY_TS_SCENARIOS]
    + [("go", s) for s in _GO_SCENARIOS]
    + [("elixir", s) for s in _ELIXIR_SCENARIOS]
)
_BULK_CASES = (
    [(lang, s) for lang in ("python", "typescript") for s in ("import_binding", "reexport_hop")]
    + [("go", "import_binding"), ("go", "ambiguous_refusal")]
    + [("elixir", "import_binding"), ("elixir", "ambiguous_refusal")]
)


@pytest.mark.parametrize("lang,scenario", _LANG_SCENARIOS)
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


@pytest.mark.parametrize("lang,scenario", _BULK_CASES)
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


@pytest.mark.parametrize("lang", ["python", "typescript", "go", "elixir"])
def test_pack_analyze_returns_uniform_analysis(lang):
    pack = get_pack(lang)
    if lang == "python":
        src = b"def helper(x):\n    return x\n"
    elif lang == "go":
        src = b"package main\n\nfunc helper(x int) int { return x }\n"
    elif lang == "elixir":
        src = b"defmodule M do\n  def helper(x), do: x\nend\n"
    else:
        src = b"export function helper(x: number) { return x; }\n"
    a = pack.analyze(pack.parse(src))
    assert isinstance(a, Analysis)
    assert a.bindings is not None
    assert isinstance(a.import_sites, list)
    if lang in ("python", "go", "elixir"):  # no re-export visibility
        assert a.exports is None
    else:
        assert a.exports is not None and "helper" in a.exports.named


@pytest.mark.parametrize("lang", ["python", "typescript", "go", "elixir"])
def test_pack_module_candidates_generation(lang):
    pack = get_pack(lang)
    if lang == "python":
        # repo root first, then the src/ layout (#167); still exactly-one-present
        assert pack.module_candidates("app.py", "core") == [
            "core.py", "core/__init__.py", "src/core.py", "src/core/__init__.py",
        ]
        assert pack.module_candidates("pkg/mod.py", ".sib") == ["pkg/sib.py", "pkg/sib/__init__.py"]
        assert pack.module_candidates("app.py", "..up") == []  # multi-dot never maps
    elif lang == "go":
        assert pack.module_candidates("app.go", "example.com/proj/helper") == [
            "helper/helper.go", "helper.go", "proj/helper/helper.go",
        ]
        assert "cmd/helper/helper.go" in pack.module_candidates(
            "cmd/app.go", "example.com/proj/helper"
        )
        assert pack.module_candidates("app.go", "fmt") == []  # no stdlib guessing
    elif lang == "elixir":
        assert pack.module_candidates("app.ex", "Helper") == [
            "helper.ex", "helper.exs", "lib/helper.ex", "lib/helper.exs",
            "test/support/helper.ex", "test/support/helper.exs",
        ]
        assert pack.module_candidates("app.ex", ":gen_statem") == []  # erlang atom
        assert "lib/demo/executive/context.ex" in pack.module_candidates(
            "lib/exec.ex", "Demo.Executive.Context"
        )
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

    go = get_pack("go")
    # Go shares the exactly-one-present rule (zero-FP), like Python.
    assert (
        go.map_module("app.go", "example.com/proj/helper", lambda c: c == "helper/helper.go")
        == "helper/helper.go"
    )
    assert (
        go.map_module(
            "app.go", "example.com/proj/helper",
            lambda c: c in ("helper/helper.go", "helper.go"),
        )
        is None
    )

    ex = get_pack("elixir")
    # Elixir shares the exactly-one-present rule (zero-FP), like Python/Go.
    assert ex.map_module("app.ex", "Helper", lambda c: c == "helper.ex") == "helper.ex"
    assert (
        ex.map_module("app.ex", "Helper", lambda c: c in ("helper.ex", "lib/helper.ex"))
        is None
    )


def test_unsupported_language_not_indexed(build_indexed):
    assert pack_for_path("x.go").language_id == "go"  # third pack registered
    assert pack_for_path("x.ex").language_id == "elixir"  # fourth pack registered
    assert pack_for_path("x.rb") is None
    assert pack_for_path("x.js") is None
    ns = build_indexed(
        {"a.rb": b"puts 1\n", "b.rb": b"puts 2\n", "c.js": b"function f(){}\n"},
        name="conf-unsupported",
    )
    assert ns.report.indexed == 0
    assert _rows(ns.g, "MATCH (f:File) RETURN count(f)")[0][0] == 0


def test_unsupported_stored_lang_resolves_none(tmp_path):
    """pack_for_path/registry None ⇒ resolution None (explicit, unchanged)."""
    g = open_graph(tmp_path / "conf-unsupported-store")
    init_schema(g)
    g.conn.execute(
        "MERGE (f:File {path:'x.rb'}) SET f.lang='ruby', f.sha256='d', "
        "f.mtime_ns=0, f.size=0, f.indexed_at=0"
    )
    ref = ExtractedRef("main", "call", 0, 4, None)
    assert resolve_ref(g, "x.rb", ref) is None
