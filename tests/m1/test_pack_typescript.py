"""TypeScript pack contract tests — docs/specs/m1.2.md §3 + §6.

Hermetic: extraction only, no store, no network. Tests target the registry
surface (get_pack / pack_for_path, m1.md §3.2), not the module path.

Grammar node names and field names below were probe-verified against the
installed tree-sitter-typescript 0.23.2 (which exposes language_typescript()
/ language_tsx(), NOT the language()/tsx() names the spec draft cites).
"""

import pytest

from glyphon.packs import ExtractedImport, get_pack, pack_for_path


def _extract(source: bytes, path: str = "a.ts"):
    pack = get_pack("typescript")
    # m1.2.md §3 RESOLVED: optional parse_path(path, source); default parse().
    parse_path = getattr(pack, "parse_path", None)
    tree = parse_path(path, source) if parse_path is not None else pack.parse(source)
    return pack.extract(tree, source)


def _by_name(symbols, name_path):
    return [s for s in symbols if s.name_path == name_path]


# --- symbols (m1.2.md §3, §6) -----------------------------------------------


def test_symbols_util(ts_fixture_sources):
    symbols, _, _ = _extract(ts_fixture_sources["util.ts"], "util.ts")

    assert {(s.name_path, s.kind) for s in symbols} == {
        ("helper", "function"),
        ("Calc", "class"),
        ("Calc/double", "method"),
    }


def test_ranges_util_include_export(ts_fixture_sources):
    source = ts_fixture_sources["util.ts"]
    symbols, _, _ = _extract(source, "util.ts")

    helper = _by_name(symbols, "helper")[0]
    assert source[helper.start_byte : helper.end_byte] == (
        b"export function helper(x: number): number { return x + 1; }"
    )
    # body = statement_block (braces included)
    assert source[helper.body_start : helper.body_end] == b"{ return x + 1; }"

    calc = _by_name(symbols, "Calc")[0]
    assert source[calc.start_byte : calc.end_byte] == (
        b"export class Calc { double(x: number) { return helper(x) * 2; } }"
    )
    # class body = the member block
    assert source[calc.body_start : calc.body_end] == (
        b"{ double(x: number) { return helper(x) * 2; } }"
    )

    double = _by_name(symbols, "Calc/double")[0]
    assert source[double.start_byte : double.end_byte].startswith(b"double(x: number)")
    assert source[double.body_start : double.body_end] == b"{ return helper(x) * 2; }"


def test_symbols_app_incl_arrow_const(ts_fixture_sources):
    symbols, _, _ = _extract(ts_fixture_sources["app.ts"], "app.ts")

    assert {(s.name_path, s.kind) for s in symbols} == {
        ("main", "function"),
        ("run", "function"),  # const run = (…) => … is a function symbol
        ("shadow", "function"),
    }


def test_arrow_const_range_includes_export(ts_fixture_sources):
    source = ts_fixture_sources["app.ts"]
    symbols, _, _ = _extract(source, "app.ts")

    run = _by_name(symbols, "run")[0]
    # export wrapper unwrapped: range covers the whole exported statement
    assert source[run.start_byte : run.end_byte] == (
        b"export const run = (x: number) => helper(x);"
    )
    # expression-bodied arrow: body is the body expression (flagged choice)
    assert source[run.body_start : run.body_end] == b"helper(x)"

    main = _by_name(symbols, "main")[0]
    assert source[main.start_byte : main.end_byte] == (
        b"export function main(): number { return helper(1); }"
    )
    assert source[main.body_start : main.body_end] == b"{ return helper(1); }"


def test_symbols_types(ts_fixture_sources):
    symbols, _, _ = _extract(ts_fixture_sources["types.ts"], "types.ts")

    assert {(s.name_path, s.kind) for s in symbols} == {
        ("Shape", "interface"),
        ("Id", "type"),
    }


def test_ranges_types(ts_fixture_sources):
    source = ts_fixture_sources["types.ts"]
    symbols, _, _ = _extract(source, "types.ts")

    shape = _by_name(symbols, "Shape")[0]
    assert source[shape.start_byte : shape.end_byte] == (
        b"export interface Shape { area(): number; }"
    )
    # interface body = the member block
    assert source[shape.body_start : shape.body_end] == b"{ area(): number; }"

    id_sym = _by_name(symbols, "Id")[0]
    assert source[id_sym.start_byte : id_sym.end_byte] == b"export type Id = string;"
    # type alias body = the type expression
    assert source[id_sym.body_start : id_sym.body_end] == b"string"


def test_const_non_function_initializer_is_not_symbol():
    symbols, _, _ = _extract(b"export const n = 42;\n")
    assert symbols == []


def test_const_function_expression_is_function():
    source = b"const fn = function (x: number) { return x; };\n"
    symbols, _, _ = _extract(source)

    assert [(s.name_path, s.kind) for s in symbols] == [("fn", "function")]
    fn = symbols[0]
    assert source[fn.body_start : fn.body_end] == b"{ return x; }"


# --- refs (m1.2.md §3, §6) ---------------------------------------------------


def test_refs_call_in_function(ts_fixture_sources):
    source = ts_fixture_sources["app.ts"]
    _, refs, _ = _extract(source, "app.ts")

    hits = [r for r in refs if r.target_name == "helper" and r.in_symbol == "main"]
    assert len(hits) == 1
    assert hits[0].kind == "call"
    assert source[hits[0].start_byte : hits[0].end_byte] == b"helper(1)"


def test_refs_call_in_arrow(ts_fixture_sources):
    source = ts_fixture_sources["app.ts"]
    _, refs, _ = _extract(source, "app.ts")

    hits = [r for r in refs if r.target_name == "helper" and r.in_symbol == "run"]
    assert len(hits) == 1
    assert hits[0].kind == "call"
    assert source[hits[0].start_byte : hits[0].end_byte] == b"helper(x)"


def test_refs_call_in_method(ts_fixture_sources):
    source = ts_fixture_sources["util.ts"]
    _, refs, _ = _extract(source, "util.ts")

    hits = [r for r in refs if r.in_symbol == "Calc/double"]
    assert len(hits) == 1
    assert hits[0].kind == "call"
    assert hits[0].target_name == "helper"
    assert source[hits[0].start_byte : hits[0].end_byte] == b"helper(x)"


def test_refs_attribute_call(ts_fixture_sources):
    source = ts_fixture_sources["misc.ts"]
    _, refs, _ = _extract(source, "misc.ts")

    hits = [r for r in refs if r.in_symbol == "attr"]
    assert len(hits) == 1
    assert hits[0].kind == "attribute_call"
    assert hits[0].target_name == "obj.method"  # full dotted text
    assert source[hits[0].start_byte : hits[0].end_byte] == b"obj.method()"


def test_refs_new_expression_is_call(ts_fixture_sources):
    source = ts_fixture_sources["misc.ts"]
    _, refs, _ = _extract(source, "misc.ts")

    hits = [r for r in refs if r.in_symbol == "made"]
    assert len(hits) == 1
    assert hits[0].kind == "call"  # constructor use
    assert hits[0].target_name == "Calc"
    assert source[hits[0].start_byte : hits[0].end_byte] == b"new Calc()"


def test_module_level_call_has_no_in_symbol():
    source = b"helper(3);\n"
    _, refs, _ = _extract(source)

    assert len(refs) == 1
    assert refs[0].target_name == "helper"
    assert refs[0].kind == "call"
    assert refs[0].in_symbol is None


# --- imports (m1.2.md §3, §6) ------------------------------------------------


def test_imports_module_string_unquoted(ts_fixture_sources):
    _, _, imports = _extract(ts_fixture_sources["app.ts"], "app.ts")

    assert imports == [
        ExtractedImport(module="./util", names=["helper"], source_names=["helper"], alias=None)
    ]


def test_import_alias_bound_and_source_names():
    _, _, imports = _extract(b'import { a, b as c } from "./m";\n')

    assert imports == [
        ExtractedImport(module="./m", names=["a", "c"], source_names=["a", "b"], alias=None)
    ]


def test_import_default_binds_local_name():
    _, _, imports = _extract(b'import lodash from "lodash";\n')

    assert len(imports) == 1
    assert imports[0].module == "lodash"
    assert imports[0].names == ["lodash"]
    assert imports[0].alias is None
    # spec does not pin source_names for a default import (no original name);
    # accept the mirrored local name or the semantic "default" (flagged).
    assert imports[0].source_names in (["lodash"], ["default"])


def test_import_namespace_alias():
    _, _, imports = _extract(b'import * as ns from "./util";\n')

    assert imports == [
        ExtractedImport(module="./util", names=[], source_names=[], alias="ns")
    ]


def test_import_type_treated_identically():
    _, _, imports = _extract(b'import type { T } from "./types";\n')

    assert imports == [
        ExtractedImport(module="./types", names=["T"], source_names=["T"], alias=None)
    ]


# --- registry + tsx + tolerance (m1.2.md §3, §6) -----------------------------


def test_registry():
    pack = get_pack("typescript")
    assert pack.language_id == "typescript"
    assert ".ts" in pack.extensions
    assert ".tsx" in pack.extensions

    assert pack_for_path("a.ts").language_id == "typescript"
    assert pack_for_path("a.tsx").language_id == "typescript"
    assert pack_for_path("a.py").language_id == "python"
    assert pack_for_path("a.rs") is None
    with pytest.raises(KeyError):
        get_pack("nope")


def test_tsx_arrow_component_parses_via_tsx():
    pack = get_pack("typescript")
    source = b"const C = () => <div/>;\n"
    parse_path = getattr(pack, "parse_path", None)
    tree = parse_path("C.tsx", source) if parse_path is not None else pack.parse(source)

    # the plain TS grammar ERRORs on JSX; a clean tree proves tsx dispatch
    assert not tree.root_node.has_error
    symbols, _, _ = pack.extract(tree, source)
    assert [(s.name_path, s.kind) for s in symbols] == [("C", "function")]


def test_tolerant_on_bad_syntax():
    symbols, refs, imports = _extract(b"function broken(")

    # no raise; partial results are fine, shape must hold
    assert isinstance(symbols, list)
    assert isinstance(refs, list)
    assert isinstance(imports, list)