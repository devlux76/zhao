"""TypeScript pack resolution impl (language-abstraction.md §2, m3.md §3.5,
bugs ae74488 / fb814aa): export visibility, module-candidate GENERATION and the
rule-2 named/default/re-export target hop.

Stays as the TS pack's impl module, imported by TypeScriptPack (the contract
seam). The selection ALGORITHM (first-present — frozen m1.2 behavior) stays
language-neutral in core (resolve_modules._map_ts_module); TypeScriptPack
.map_module dispatches to it. Pure over callbacks so the graph-backed
resolve_ref and the bulk MapResolver share it identically (m1.4 §2.1 shape
identity).

A named import may only bind a NAMED export of the target module; a default
export's internal name is invisible to ``import { n }`` (ae74488). Re-export
chains (``export { n } from './m'``) follow ONE hop to the original definition
(fb814aa).
"""

import posixpath
from dataclasses import dataclass

from tree_sitter import Tree

from glyphon.packs import ExtractedImport
from glyphon.packs.typescript import _LEX_DECLS, _module_string, _text


@dataclass(frozen=True)
class TSExports:
    """Export visibility (m3.md §3.5): named import names; default-export
    internal name (NOT named, ae74488); export-from re-export hops (fb814aa).
    """

    named: frozenset[str]
    default_name: str | None
    reexports: tuple[ExtractedImport, ...]


def analyze_exports(tree: Tree) -> TSExports:
    """Module-level export visibility (named set, default name, re-export hops)."""
    named: set[str] = set()
    default_name: str | None = None
    reexports: list[ExtractedImport] = []
    for node in tree.root_node.children:
        if node.type != "export_statement":
            continue
        is_default = any(ch.type == "default" for ch in node.children)
        decl = node.child_by_field_name("declaration")
        if is_default:
            if decl is not None:
                nm = decl.child_by_field_name("name")
                if nm is not None:
                    default_name = _text(nm)
            continue  # a default export adds NO named visibility (ae74488)
        if decl is not None:
            if decl.type in _LEX_DECLS:
                for ch in decl.children:
                    if ch.type == "variable_declarator":
                        nm = ch.child_by_field_name("name")
                        if nm is not None and nm.type == "identifier":
                            named.add(_text(nm))
            else:
                nm = decl.child_by_field_name("name")
                if nm is not None:
                    named.add(_text(nm))
        clause = next((ch for ch in node.children if ch.type == "export_clause"), None)
        if clause is None:
            continue
        source = node.child_by_field_name("source")
        module = _module_string(source) if source is not None else None
        for spec in clause.children:
            if spec.type != "export_specifier":
                continue
            nm = spec.child_by_field_name("name")
            if nm is None:
                continue
            al = spec.child_by_field_name("alias")
            original = _text(nm)
            exported = _text(al) if al is not None else original
            named.add(exported)
            if module is not None:  # export-from: a re-export hop (fb814aa)
                reexports.append(ExtractedImport(module, [exported], [original], None))
    return TSExports(frozenset(named), default_name, tuple(reexports))


def ts_module_candidates(file: str, module: str) -> list[str]:
    """Pure candidate list for a TS module specifier (m1.2.md §4).

    Relative (./x, ../x): resolve against the importing file's dir, then try
    x.ts, x.tsx, x/index.ts, x/index.tsx. Bare (pkg/sub): repo-root ONLY —
    node_modules is out of scope and never guessed. First present file wins.
    """
    if not module:
        return []
    if module.startswith("./") or module.startswith("../") or module in (".", ".."):
        base = posixpath.dirname(file)
        target = posixpath.normpath(posixpath.join(base, module))
        return [target + ".ts", target + ".tsx", target + "/index.ts", target + "/index.tsx"]
    return [module + ".ts", module + ".tsx", module + "/index.ts", module + "/index.tsx"]


def ts_target_ids(f, n, plain_ids, analysis_for, hop_mapper):
    """Symbol ids a TS import of name ``n`` from module-file ``f`` may bind.

    plain_ids(f, n): direct DEFINES lookup. analysis_for(f): the target file's
    Analysis, or None. hop_mapper(module): f-relative module -> unique present
    file | None. Conservative (zero-FP): unrecoverable source, non-exported
    names and ambiguous hops ⇒ [].
    """
    analysis = analysis_for(f)
    if analysis is None:
        return []
    exports = analysis.exports
    if exports is None:
        return []
    if n == "default":
        # A default import binds the default-export symbol by its internal name.
        if exports.default_name is None:
            return []
        return plain_ids(f, exports.default_name)
    if n in exports.named:
        ids = plain_ids(f, n)
        if ids:
            return ids  # f defines n locally (export decl or local export clause)
    # Re-export hop: export { n } from './m' / export { src as n } from './m'.
    hops = [imp for imp in exports.reexports if n in imp.names]
    if len(hops) != 1:
        return []  # no re-export, or ambiguous (zero-FP)
    imp = hops[0]
    idx = imp.names.index(n)
    src = imp.source_names[idx] if idx < len(imp.source_names) else n
    target = hop_mapper(imp.module)
    if target is None:
        return []
    return plain_ids(target, src)
