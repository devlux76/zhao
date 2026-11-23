"""Regressions for bug fb814aa: TS pack recall gaps from the filed cases.

Contract (docs/specs/m3.md §3.5): "recall gaps closed per the filed cases".
The filed body (ffbb881 #0) lists four cases:

* generator_function_declaration invisible — the real recall gap (standard
  TS/JS). A named import of a generator must resolve to its definition.
* enum_declaration invisible.
* module_declaration (namespace) invisible.
* ``export { a } from './x'`` records nothing — re-export chains invisible.

Ground-truth fixtures are built directly from those filed cases. Hermetic:
tmp_path repos/stores, one Ladybug handle per store, no network.

FLAGGED AMBIGUITY: the original bug body labels enum / namespace / re-export
"spec never promised — document", while m3.md §3.5 asks to close the recall
gaps "per the filed cases". These tests take the stronger §3.5 reading:
enum/namespace are pinned at SYMBOL VISIBILITY (they are values, so a call-ref
USES edge is not a meaningful observable), and the re-export is pinned as a
resolved chain. If the chosen resolution is "document only", those three tests
are the ones to revisit; the generator test is the unambiguous real gap.
"""

from m3.ts_hardening_util import index, resolved, symbol_paths

GENERATOR_SOURCES = {
    "gen.ts": (
        b"export function* gen(): Generator<number> { yield 1; }\n"
    ),
    "usegen.ts": (
        b'import { gen } from "./gen";\n'
        b"export function go() { return gen().next(); }\n"
    ),
}

ENUM_SOURCES = {
    "colors.ts": b"export enum Color { Red, Green }\n",
    "useenum.ts": (
        b'import { Color } from "./colors";\n'
        b"export function go() { return Color.Red; }\n"
    ),
}

NAMESPACE_SOURCES = {
    "ns.ts": (
        b"export namespace Utils { export function hi(): number { return 1; } }\n"
    ),
    "usens.ts": (
        b'import { Utils } from "./ns";\n'
        b"export function go() { return Utils.hi(); }\n"
    ),
}

REEXPORT_SOURCES = {
    "a.ts": b"export function helper(x: number): number { return x; }\n",
    "barrel.ts": b'export { helper } from "./a";\n',
    "app.ts": (
        b'import { helper } from "./barrel";\n'
        b"export function go(): number { return helper(1); }\n"
    ),
}

FUNCTION_CONTROL_SOURCES = {
    "a.ts": b"export function helper(x: number): number { return x; }\n",
    "app.ts": (
        b'import { helper } from "./a";\n'
        b"export function go(): number { return helper(1); }\n"
    ),
}


def test_generator_named_import_resolves(tmp_path):
    # generator_function_declaration is a standard TS/JS declaration; a named
    # import of it must resolve exactly like a normal function declaration.
    g = index(tmp_path, "generator", GENERATOR_SOURCES)

    assert ("usegen.ts", "gen", "go", "gen.ts", "gen") in resolved(g)


def test_enum_declaration_is_indexed_as_symbol(tmp_path):
    g = index(tmp_path, "enum", ENUM_SOURCES)

    assert "Color" in symbol_paths(g)


def test_namespace_declaration_is_indexed_as_symbol(tmp_path):
    g = index(tmp_path, "namespace", NAMESPACE_SOURCES)

    assert "Utils" in symbol_paths(g)


def test_reexport_chain_resolves_to_original_definition(tmp_path):
    g = index(tmp_path, "reexport", REEXPORT_SOURCES)

    assert ("app.ts", "helper", "go", "a.ts", "helper") in resolved(g)


def test_plain_function_declaration_control_still_resolves(tmp_path):
    # Control: proves the fixture/harness shape; stays green across the fix.
    g = index(tmp_path, "control", FUNCTION_CONTROL_SOURCES)

    assert ("app.ts", "helper", "go", "a.ts", "helper") in resolved(g)
