"""Import visibility and module-attribute resolution (``mod.func()``), split
out of zhao.resolve (500-line rule). Pure over the pack's Analysis and the
mapper/target_ids callbacks, so the graph-backed resolve_ref and the bulk
MapResolver share them exactly like _resolve_core. zhao.resolve re-exports
every name here (graph.__getattr__ reaches ``_visible_imports`` through it).
"""

from __future__ import annotations

from zhao.packs import EXTERNAL_REF_KIND, ExtractedImport, ExtractedRef


def _bound_names(imp: ExtractedImport) -> list[str]:
    """Local names an import binds: from-import names, or for a plain
    ``import a.b [as z]`` the alias / first dotted segment."""
    if imp.names:
        return imp.names
    return [imp.alias if imp.alias is not None else imp.module.split(".")[0]]


def _external_shadowed_by_repo(ref: ExtractedRef, imports, mapper) -> bool:
    """An ``external_call`` whose name is imported from an IN-REPO module.

    ``_mark_external`` runs at extract time and only sees
    ``sys.stdlib_module_names``; a repo module (``types.py`` / ``types/``)
    shadows the stdlib name, so the import really binds the repo symbol. When
    such a ref does not resolve it is a broken call, not external."""
    if ref.kind != EXTERNAL_REF_KIND:
        return False
    return any(
        ref.target_name in imp.names and mapper(imp.module) is not None
        for imp in imports
    )


def _shadowed(name: str, ref: ExtractedRef, bindings, syms) -> bool:
    """Rules 0a/0b/0c for a module qualifier: any local, class-body or
    module-level (re)binding of ``name`` other than an import makes it uncertain."""
    for scope in bindings.functions:
        if scope.start_byte <= ref.start_byte < scope.end_byte:
            if name in scope.names or scope.has_star:
                return True
    if ref.in_symbol is not None:
        for cs in bindings.classes:
            if (
                cs.start_byte <= ref.start_byte < cs.end_byte
                and ref.in_symbol == cs.name_path
                and name in cs.names
            ):
                return True
    if bindings.module_other.get(name, 0) or bindings.module_defs.get(name, 0):
        return True
    return any(np == name for _sid, np in syms)


def _resolve_attribute(
    ref: ExtractedRef, analysis, syms, mapper, target_ids, vcache: dict | None = None
) -> int | None:
    """Module-attribute calls: ``mod.func()`` / ``pkg.mod.func()`` / ``alias.func()``.

    The qualifier must be bound by a VISIBLE import to a module that maps to a
    repo file (the pack's exactly-one mapper), the qualifier must not be
    rebound anywhere in scope, and the module file must define ``func``
    (one-hop re-export allowed, via target_ids). Anything else (instance
    attributes ``self.x()``, objects, stdlib modules, wildcards) stays
    unresolved: zero false positives, same contract as _resolve_core.

    Bindings recognised (``q`` = first segment, ``qual`` = all but the last):
      ``import a.b``          -> ``a.b.f()`` when qual == "a.b"
      ``import a.b as q``     -> ``q.f()``
      ``from p import m [as q]`` -> ``q.f()`` when ``p.m`` is a repo module and
                                 ``p`` does not itself define ``m``
    """
    segs = ref.target_name.split(".")
    if len(segs) < 2 or not all(seg.isidentifier() for seg in segs):
        return None
    q, name, qual = segs[0], segs[-1], ".".join(segs[:-1])
    bindings, import_sites = analysis.bindings, analysis.import_sites
    if _shadowed(q, ref, bindings, syms):
        return None
    found: set[int] = set()
    for imp in _visible_imports(bindings, import_sites, ref, vcache):
        module = None
        if not imp.names:  # plain `import x.y [as z]`
            if imp.alias is not None:
                if imp.alias == q and len(segs) == 2:
                    module = imp.module
            elif imp.module == qual:
                module = imp.module
        elif "*" in imp.names:
            return None  # a wildcard may bind q to anything
        elif len(segs) == 2 and q in imp.names:
            idx = imp.names.index(q)
            src = imp.source_names[idx] if idx < len(imp.source_names) else q
            base = imp.module
            if not base or base.startswith(".."):
                continue
            base_file = mapper(base) if base != "." else None
            if base_file is not None and list(target_ids(base_file, src)):
                return None  # q is an object defined in p, not a submodule
            module = ("." + src) if base == "." else (base + "." + src)
        if module is None:
            continue
        target = mapper(module)
        if target is None:
            continue  # stdlib / third-party module: not ours
        found.update(target_ids(target, name))
    return next(iter(found)) if len(found) == 1 else None


def _visible_imports(
    bindings, import_sites, ref: ExtractedRef, vcache: dict | None = None
) -> list[ExtractedImport]:
    """Imports visible in the ref's scope chain (m1.2.md §5b.3).

    A module-level import (no enclosing function scope) is visible everywhere.
    A function-local import is visible only to refs inside that same function
    scope (or nested within it) — a local import in sibling function g must
    not block or feed resolution of a call in f.

    The per-ref scan costs |sites| x |functions| and dominated the apply/undo
    refresh once the graph probes were removed (db6a7da). With ``vcache``, each
    bindings object is grouped ONCE — module-level sites plus sites bucketed
    by their innermost enclosing function, exactly the classification the
    uncached loop computes — and a ref only scans the buckets. Membership is
    identical; the returned ORDER may differ (module sites first), which is
    inert: both consumers only test ``t in imp.names`` (rule 1) or union into
    a ``found`` SET (rule 2)."""
    if vcache is None:
        visible: list[ExtractedImport] = []
        for sb, _eb, imp in import_sites:
            enc = None
            for sc in bindings.functions:
                if sc.start_byte <= sb < sc.end_byte:
                    if enc is None or sc.start_byte > enc.start_byte:
                        enc = sc  # innermost enclosing function scope
            if enc is None or (enc.start_byte <= ref.start_byte < enc.end_byte):
                visible.append(imp)
        return visible
    key = id(bindings)
    hit = vcache.get(key)
    if hit is None or hit[0] is not bindings:
        module_sites: list[ExtractedImport] = []
        by_scope: dict[object, list] = {}
        for sb, _eb, imp in import_sites:
            enc = None
            for sc in bindings.functions:
                if sc.start_byte <= sb < sc.end_byte:
                    if enc is None or sc.start_byte > enc.start_byte:
                        enc = sc
            if enc is None:
                module_sites.append(imp)
            else:
                by_scope.setdefault(enc, []).append(imp)
        hit = (bindings, module_sites, by_scope)
        if len(vcache) > 512:  # strong refs bound the cache's memory
            vcache.clear()
        vcache[key] = hit
    visible = list(hit[1])
    for sc, sites in hit[2].items():
        if sc.start_byte <= ref.start_byte < sc.end_byte:
            visible.extend(sites)
    return visible
