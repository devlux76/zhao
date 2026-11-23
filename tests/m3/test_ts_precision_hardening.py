"""Regression for bug ae74488: a TS default export's internal name must NOT
satisfy an illegal named import.

Contract (docs/specs/m3.md §3.5): zero false positives is universal. Only the
exported name of a symbol is visible to a named import; the internal name of a
``export default function helper`` is not an exported name, so
``import { helper } from './mod'`` must stay UNRESOLVED (it is a TS compile
error). A named export of the same function remains resolvable (control).

Ground-truth fixtures built from the filed bug body (aaee774 #0). Hermetic:
tmp_path repo + store only; one Ladybug handle per store. No network.

Flagged: the contract pins the RESOLUTION outcome, not how export visibility
is represented internally (a visibility flag, an export-name list, a distinct
kind, ...). The tests assert only the observable USES edges.
"""

from m3.ts_hardening_util import index, resolved, symbol_paths, unresolved

DEFAULT_EXPORT_SOURCES = {
    "mod.ts": (
        b"export default function helper(x: number): number { return x + 1; }\n"
    ),
    "app.ts": (
        b'import { helper } from "./mod";\n'
        b"export function go(): number { return helper(1); }\n"
    ),
}

NAMED_EXPORT_SOURCES = {
    "mod.ts": (
        b"export function helper(x: number): number { return x + 1; }\n"
    ),
    "app.ts": (
        b'import { helper } from "./mod";\n'
        b"export function go(): number { return helper(1); }\n"
    ),
}


def test_default_export_internal_name_does_not_resolve_named_import(tmp_path):
    # Arrange: mod.ts exports `helper` ONLY as default; app.ts names it.
    g = index(tmp_path, "defexp", DEFAULT_EXPORT_SOURCES)

    # Act / Assert: the illegal named import must create NO USES edge.
    assert resolved(g) == set()


def test_default_export_case_records_the_call_as_unresolved(tmp_path):
    g = index(tmp_path, "defexp_unres", DEFAULT_EXPORT_SOURCES)

    assert ("app.ts", "helper", "go") in unresolved(g)


def test_named_export_still_resolves_control(tmp_path):
    # Control: the same named import is legal against a real named export.
    g = index(tmp_path, "named", NAMED_EXPORT_SOURCES)

    assert ("app.ts", "helper", "go", "mod.ts", "helper") in resolved(g)


def test_default_export_symbol_is_still_indexed(tmp_path):
    # The fix must hide EXPORT VISIBILITY, not delete the definition: the
    # function stays a navigable symbol (no recall regression from the FP fix).
    g = index(tmp_path, "defexp_sym", DEFAULT_EXPORT_SOURCES)

    assert "helper" in symbol_paths(g)
