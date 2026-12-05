"""Graph-checked cross-file symbol rename built on ``BaseLanguagePack`` hooks.

Exposes ``preview_rename`` and ``apply_rename``. All language-specific behavior
is delegated directly to :class:`zhao.sdk.BaseLanguagePack` methods (zero
``getattr`` probes, zero language literals), and atomic multi-file commit is
shared with :mod:`zhao.tx` via :mod:`zhao.tx_commit`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zhao import committer, fsio, indexer, journal, paths, plugins, resolver, store, tx_commit
from zhao.nav import Repo
from zhao.plugins import PackRegistry
from zhao.sdk import (
    CALL_REF_KIND,
    ExtractedRef,
    RenameContext,
    enclosing_symbol,
    whole_word_ranges,
)
from zhao.tx_commit import PlannedWrite

_SYMBOL_QUERY = (
    "MATCH (s:Symbol) WHERE s.file = $file "
    "RETURN s.id, s.file, s.name_path, s.kind, s.start_byte, s.end_byte, "
    "s.body_start, s.body_end, s.body_status, coalesce(s.signature, '') "
    "ORDER BY s.start_byte"
)
_SYMBOL_KEYS = (
    "id", "file", "name_path", "kind", "start_byte", "end_byte",
    "body_start", "body_end", "body_status", "signature",
)
_USES_QUERY = (
    "MATCH (r:Ref)-[:USES]->(s:Symbol {id: $id}) "
    "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
    "RETURN r.file, r.start_byte, r.end_byte, r.target_name, enc.name_path"
)
_IMPORTERS_QUERY = "MATCH (a:File)-[:IMPORTS]->(b:File {path: $path}) RETURN a.path"
_MULTI_TARGET_QUERY = (
    "MATCH (r:Ref {file: $file, start_byte: $sb, end_byte: $eb})-[:USES]->(s:Symbol) "
    "RETURN COUNT(DISTINCT s.id)"
)


@dataclass(frozen=True)
class _ImportBinding:
    file: str
    name_start: int
    name_end: int
    source_name: str
    bound_name: str
    module: str
    statement_start: int


@dataclass(frozen=True)
class _RenamePlan:
    path: str
    sites: list[dict[str, Any]]
    uncertainty: list[dict[str, Any]]
    diff: str
    bytes_changed: int
    sources: dict[str, bytes]
    new_sources: dict[str, bytes]
    source_revisions: dict[str, str]
    validation: dict[str, Any]


def _refusal(
    code: str, message: str, *, applied_key: bool = False, **extra: Any
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    for k, v in extra.items():
        if v is not None:
            err[k] = v
    return {"ok": False, "applied": False, "error": err} if applied_key else {"ok": False, "error": err}


def _load_symbols(repo: Repo, rel: str) -> list[dict[str, Any]]:
    """Load indexed symbol rows for an already-contained repo-relative path.

    This performs graph reads only; callers resolve any externally supplied
    path through :func:`paths.resolve_target` before calling it.
    """
    return [dict(zip(_SYMBOL_KEYS, row)) for row in store.rows(repo.store, _SYMBOL_QUERY, {"file": rel})]


def _reverse_importers(graph: store.GraphStore, target: str) -> set[str]:
    seen: set[str] = set()
    frontier = [target]
    while frontier:
        current = frontier.pop()
        for (importer,) in store.rows(graph, _IMPORTERS_QUERY, {"path": current}):
            if importer not in seen and importer != target:
                seen.add(importer)
                frontier.append(importer)
    return seen


def _multi_target_token(graph: store.GraphStore, file: str, sb: int, eb: int) -> bool:
    res = store.rows(graph, _MULTI_TARGET_QUERY, {"file": file, "sb": sb, "eb": eb})
    return bool(res and res[0][0] > 1)


def _splice_sites(source: bytes, sites: list[dict[str, Any]], new_bytes: bytes) -> bytes:
    buf = source
    for site in sorted(sites, key=lambda s: (s["start_byte"], s["end_byte"]), reverse=True):
        buf = buf[: site["start_byte"]] + new_bytes + buf[site["end_byte"] :]
    return buf


def _analysis_import_names(analysis: Any) -> set[str]:
    """Every name bound by an import statement, including aliases."""
    names: set[str] = set()
    for _start, _end, imp in analysis.import_sites:
        names.update(imp.names)
        if imp.alias:
            names.add(imp.alias)
    return names


def _renamed_scope(scope: str | None, old_np: str, new_np: str) -> str | None:
    """Rewrite an enclosing-symbol name_path when it contains the renamed symbol."""
    if scope is None:
        return None
    if scope == old_np:
        return new_np
    prefix = old_np + "/"
    if scope.startswith(prefix):
        return new_np + scope[len(old_np) :]
    return scope


def _resolves_after_rename(
    repo: Repo,
    file: str,
    source: bytes,
    pack: Any,
    ref: ExtractedRef,
    *,
    target_id: int,
    new_np: str,
    new_sources: dict[str, bytes],
    fmap: dict[str, tuple[str, str]],
    defs: dict[str, list[tuple[int, str]]],
) -> int | None:
    """Resolve a ref against planned post-rename bytes without reindexing.

    The graph still names the target by its old name_path, so the renamed
    symbol is presented under new_np and every already-planned file is
    analyzed from its new bytes. A rewritten site that no longer resolves to
    target_id has been captured by another binding, which is exactly the
    silent reference redirection this gate must refuse.
    """
    analysis = store.analyze_cached(pack, file, source)

    def plain_ids(f: str, name: str) -> list[int]:
        out: list[int] = []
        for sid, np in defs.get(f, []):
            if sid == target_id:
                np = new_np
            if np == name:
                out.append(sid)
        return out

    def analysis_for(f: str) -> Any:
        meta = fmap.get(f)
        if meta is None or meta[0] != pack.language_id:
            return None
        src = new_sources.get(f)
        if src is None:
            src = store.source_for_file(repo.store, f, meta[1])
        if src is None:
            return None
        return store.analyze_cached(pack, f, src)

    def target_ids(f: str, name: str) -> list[int]:
        return list(
            pack.target_ids(
                f,
                name,
                plain_ids,
                analysis_for,
                lambda module: resolver.graph_mapped_module(repo.store, pack, f, module),
            )
        )

    syms = [(sid, new_np if sid == target_id else np) for sid, np in defs.get(file, [])]
    return resolver.resolve_core(
        ref,
        analysis,
        syms,
        lambda module: resolver.graph_mapped_module(repo.store, pack, file, module),
        target_ids,
        {},
    )


def _plan_rename(
    repo: Repo,
    path: str,
    name_path: str,
    new_name: str,
    revision: str | None,
    strict: bool,
    reg: PackRegistry,
    *,
    applied_key: bool = False,
) -> tuple[_RenamePlan | None, dict[str, Any] | None]:
    def fail(code: str, msg: str, **kw: Any) -> tuple[None, dict[str, Any]]:
        return None, _refusal(code, msg, applied_key=applied_key, **kw)

    with store.read_view(repo.store):
        try:
            rel, disk_path = paths.resolve_target(repo.root, str(path))
        except paths.OutsideRepoError as exc:
            return fail("outside_active_root", str(exc), path=str(path))
        pack = plugins.pack_for_path(rel, reg)
        if pack is None:
            suffix = Path(rel).suffix
            return fail("unsupported_language", f"no language pack is installed for {suffix!r}", path=rel, suffix=suffix)

        fmap = store.file_map(repo.store)
        meta = fmap.get(rel)
        if meta is None:
            if not disk_path.is_file():
                return fail("missing_file", f"{rel!r} is not on disk", path=rel)
            return fail("unindexed_file", f"{rel!r} is not indexed", path=rel)
        try:
            src = fsio.contained_read(repo.root, rel)
        except paths.OutsideRepoError as exc:
            return fail("outside_active_root", str(exc), path=rel)
        except OSError:
            return fail("stale_revision", f"{rel!r} is missing or unreadable on disk", path=rel)
        live_rev = journal.sha256_bytes(src)
        if live_rev != meta[0]:
            return fail("stale_revision", f"{rel!r} changed on disk since it was indexed", path=rel, revision=live_rev, indexed_revision=meta[0])
        if revision is not None and revision != live_rev:
            return fail("stale_revision", f"{rel!r} revision does not match pinned revision", path=rel, revision=live_rev)

        syms = _load_symbols(repo, rel)
        matches = [s for s in syms if s["name_path"] == name_path]
        if not matches:
            matches = [s for s in syms if pack.matches_bare_name(s["name_path"], name_path)]
        if not matches:
            return fail("unknown_target", f"symbol {name_path!r} not found in {rel!r}", path=rel, name_path=name_path)
        if len(matches) > 1:
            return fail("ambiguous_target", f"symbol {name_path!r} is ambiguous in {rel!r}", path=rel, candidates=[s["name_path"] for s in matches])
        sym = matches[0]
        canonical_np = sym["name_path"]

        if not pack.is_renameable_symbol(sym):
            return fail("unknown_target", f"{canonical_np!r} in {rel!r} is not renameable", path=rel, name_path=canonical_np)
        if not pack.is_valid_identifier(new_name, sym["kind"]):
            return fail("invalid_identifier", f"{new_name!r} is not a valid identifier for {sym['kind']!r}", path=rel)

        old = pack.rename_identifier(canonical_np)
        old_b, new_b = old.encode("utf-8"), new_name.encode("utf-8")
        new_np = pack.renamed_name_path(canonical_np, new_name)

        use_rows = store.rows(repo.store, _USES_QUERY, {"id": sym["id"]})
        use_files = {row[0] for row in use_rows}
        candidate_files = {rel} | use_files | _reverse_importers(repo.store, rel)

        # The graph above is the only source of rename sites, so a file that was
        # unrelated (or absent) at index time could have gained an import+call
        # since then and would be missing from ``candidate_files``. Verify no
        # such drift exists outside the candidate set; otherwise refuse instead
        # of renaming the definition and silently leaving the new caller broken
        # (PR #106). Escaping paths are not read here; an actual read of one
        # refuses ``outside_active_root`` below.
        for stale in indexer.stale_files(repo.root, repo.store, pack_registry=reg):
            if stale in candidate_files:
                continue
            try:
                _, stale_path = paths.resolve_target(repo.root, stale)
            except paths.OutsideRepoError as exc:
                return fail("outside_active_root", str(exc), path=stale)
            if stale in fmap:
                return fail(
                    "stale_revision",
                    f"{stale!r} changed on disk since it was indexed; reindex before renaming",
                    path=stale,
                )
            # A file added since indexing is not in the graph at all. If it
            # already mentions the identifier, the rename would silently miss
            # that new site, so refuse until a reindex includes it.
            if plugins.pack_for_path(stale, reg) is None:
                continue
            try:
                stale_src = fsio.contained_read(repo.root, stale)
            except paths.OutsideRepoError as exc:
                return fail("outside_active_root", str(exc), path=stale)
            except OSError:
                continue
            if whole_word_ranges(stale_src, old):
                return fail(
                    "stale_revision",
                    f"{stale!r} is not indexed but references {old!r} on disk; reindex before renaming",
                    path=stale,
                )

        sources: dict[str, bytes] = {}
        source_revisions: dict[str, str] = {}
        outlines: dict[str, list[dict[str, Any]]] = {}
        packs: dict[str, Any] = {}
        trees: dict[str, Any] = {}
        file_import_bounds: dict[str, set[str]] = {}
        imports: list[_ImportBinding] = []

        for f in sorted(candidate_files):
            f_meta = fmap.get(f)
            if f_meta is None:
                return fail("stale_revision", f"{f!r} is no longer indexed", path=f)
            f_pack = plugins.pack_for_path(f, reg)
            if f_pack is None:
                continue
            try:
                _, safe_path = paths.resolve_target(repo.root, f)
            except paths.OutsideRepoError as exc:
                return fail("outside_active_root", str(exc), path=f)
            try:
                f_src = fsio.contained_read(repo.root, f)
            except paths.OutsideRepoError as exc:
                return fail("outside_active_root", str(exc), path=f)
            except OSError:
                return fail("stale_revision", f"{f!r} is missing or unreadable on disk", path=f)
            f_rev = journal.sha256_bytes(f_src)
            if f_rev != f_meta[0]:
                return fail("stale_revision", f"{f!r} changed on disk since it was indexed", path=f, revision=f_rev, indexed_revision=f_meta[0])
            sources[f], source_revisions[f] = f_src, f_rev
            outlines[f] = syms if f == rel else _load_symbols(repo, f)
            packs[f] = f_pack
            trees[f] = store.parse_cached(f_pack, f, f_src)

            bounds: set[str] = set()
            for site in f_pack.rename_import_sites(trees[f]):
                if site.bound_name:
                    bounds.add(site.bound_name)
                if not site.bound_name or site.source_name != old:
                    continue
                bound_end = site.name_start + len(site.bound_name.encode("utf-8"))
                syn_ref = ExtractedRef(site.bound_name, CALL_REF_KIND, site.name_start, bound_end, None)
                if resolver.resolve_ref(repo.store, f, syn_ref, pack_registry=reg) == sym["id"]:
                    imports.append(
                        _ImportBinding(f, site.name_start, site.name_end, site.source_name, site.bound_name, site.module, site.statement_start)
                    )
            file_import_bounds[f] = bounds

        affected = {rel} | (use_files & sources.keys()) | {b.file for b in imports}
        def_rng = pack.definition_name_range(trees[rel], sym["start_byte"])
        if def_rng is None:
            ds, de = sym["start_byte"], sym["start_byte"] + len(old_b)
            if sources[rel][ds:de] != old_b:
                return fail("unknown_target", f"cannot locate definition name range for {canonical_np!r} in {rel!r}", path=rel, name_path=canonical_np)
        else:
            ds, de = def_rng
        own = sources[rel][ds:de]

        site_map: dict[tuple[str, int, int], str] = {}
        site_in_symbol: dict[tuple[str, int, int], str | None] = {}
        for f, sb, eb, _tname, _enc in use_rows:
            if f not in trees:
                continue
            node = trees[f].root_node.named_descendant_for_byte_range(sb, eb)
            if node is None or (node.start_byte, node.end_byte) != (sb, eb):
                continue
            ident = packs[f].reference_name_node(node)
            if ident is not None and ident.text == old_b:
                rng: tuple[int, int] | None = (ident.start_byte, ident.end_byte)
            else:
                rng = packs[f].reference_segment_range(node, old_b, own)
            if rng is None or _multi_target_token(repo.store, f, sb, eb):
                continue
            site_map[(f, rng[0], rng[1])] = "use"
            site_in_symbol[(f, rng[0], rng[1])] = _enc

        for b in imports:
            site_map[(b.file, b.name_start, b.name_end)] = "import"
        site_map[(rel, ds, de)] = "definition"

        sites = [
            {"file": f, "start_byte": sb, "end_byte": eb, "kind": kind}
            for (f, sb, eb), kind in sorted(site_map.items())
        ]

        new_sources: dict[str, bytes] = {}
        per_file_validation: dict[str, dict[str, Any]] = {}
        for f in sorted(affected):
            updated = _splice_sites(sources[f], [s for s in sites if s["file"] == f], new_b)
            vres = tx_commit.validate_bytes(f, updated, pack_registry=reg, root=repo.root)
            per_file_validation[f] = vres
            if not vres["ok"]:
                return fail(vres.get("error_code", "syntax_rejected"), f"renaming {canonical_np!r} to {new_name!r} produced syntax errors in {f!r}", path=f, validation=vres)
            new_sources[f] = updated

        if any(s["name_path"] == new_np for s in outlines[rel]):
            return fail("collision", f"symbol {new_np!r} already exists in {rel!r}", path=rel)
        if not pack.sibling_scope(canonical_np):
            # The defining module is a collision scope too. Extracted symbols
            # miss plain assignments and imports, and excluding rel here let
            # 'def foo' become 'def taken' beside an existing 'taken' binding.
            def_analysis = store.analyze_cached(pack, rel, sources[rel])
            def_bound = (
                set(def_analysis.bindings.module_defs)
                | set(def_analysis.bindings.module_other)
                | _analysis_import_names(def_analysis)
                | file_import_bounds.get(rel, set())
            )
            if new_name in def_bound:
                return fail("collision", f"{new_name!r} collides with an existing binding in {rel!r}", path=rel)
            # An unaliased import binds new_name in the importing module once
            # its source name is rewritten. Aliased imports keep their bound
            # name, so only these files can gain a module-scope collision.
            importer_files = {b.file for b in imports if b.bound_name == b.source_name} - {rel}
            for f in sorted(importer_files):
                analysis = store.analyze_cached(packs[f], f, sources[f])
                bound = (
                    set(analysis.bindings.module_defs)
                    | set(analysis.bindings.module_other)
                    | _analysis_import_names(analysis)
                    | file_import_bounds.get(f, set())
                )
                if new_name in bound:
                    return fail("collision", f"{new_name!r} collides with an existing binding in {f!r}", path=f)

        # Rewritten sites must still resolve to the target after the rename.
        # A parameter, local, nested-scope binding or competing import with
        # the new name would capture the reference even though the definition
        # file itself looked clean.
        fmap_now = store.file_meta_map(repo.store)
        defs_now = store.defs_map(repo.store)
        import_by_key = {(b.file, b.name_start, b.name_end): b for b in imports}
        for s in sites:
            f, sb, eb, kind = s["file"], s["start_byte"], s["end_byte"], s["kind"]
            if kind == "definition":
                continue
            if kind == "import":
                binding = import_by_key.get((f, sb, eb))
                if binding is None:
                    continue
                post_analysis = store.analyze_cached(packs[f], f, new_sources[f])
                post_names: set[str] = set()
                for stmt_start, _stmt_end, imp in post_analysis.import_sites:
                    if stmt_start == binding.statement_start:
                        post_names.update(imp.names)
                target = new_name if new_name in post_names else binding.bound_name
                in_symbol = None
            else:
                target = new_name
                in_symbol = _renamed_scope(
                    site_in_symbol.get((f, sb, eb)), canonical_np, new_np
                )
            ref = ExtractedRef(target, CALL_REF_KIND, sb, sb + len(new_b), in_symbol)
            try:
                resolves = _resolves_after_rename(
                    repo,
                    f,
                    new_sources[f],
                    packs[f],
                    ref,
                    target_id=sym["id"],
                    new_np=new_np,
                    new_sources=new_sources,
                    fmap=fmap_now,
                    defs=defs_now,
                )
            except paths.OutsideRepoError as exc:
                return fail("outside_active_root", str(exc), path=getattr(exc, "path", f))
            if resolves != sym["id"]:
                return fail(
                    "collision",
                    f"renaming {canonical_np!r} to {new_name!r} would redirect a reference in {f!r}",
                    path=f,
                    start_byte=sb,
                    end_byte=sb + len(new_b),
                )

        covered: dict[str, set[tuple[int, int]]] = {}
        for s in sites:
            covered.setdefault(s["file"], set()).add((s["start_byte"], s["end_byte"]))

        unc_map: dict[tuple[str, int], dict[str, Any]] = {}
        for f in sorted(sources):
            f_cov = covered.get(f, set())
            for sb, eb in whole_word_ranges(sources[f], old):
                if (sb, eb) in f_cov or packs[f].is_non_code_span(trees[f], sb, eb):
                    continue
                unc_map.setdefault(
                    (f, sb),
                    {"file": f, "start_byte": sb, "end_byte": eb, "reason": "unresolved_occurrence", "in_symbol": enclosing_symbol(sb, outlines[f])},
                )

        for b in imports:
            if packs[b.file].is_reexport_import(b.file, b.module):
                unc_map.setdefault(
                    (b.file, b.name_start),
                    {"file": b.file, "start_byte": b.name_start, "end_byte": b.name_end, "reason": "reexport_binding", "in_symbol": enclosing_symbol(b.name_start, outlines[b.file])},
                )

        if _multi_target_token(repo.store, rel, ds, de):
            unc_map.setdefault(
                (rel, ds),
                {"file": rel, "start_byte": ds, "end_byte": de, "reason": "delegate_definition_token", "in_symbol": canonical_np},
            )

        meta_map = store.file_meta_map(repo.store)

        read_refusal: dict[str, str] | None = None

        def _pack_files() -> list[str]:
            # Metadata-only: this never reads bytes. Indexed paths that now
            # resolve outside the active root are omitted, and listing one is
            # itself an ``outside_active_root`` refusal after the callback.
            nonlocal read_refusal
            out: list[str] = []
            for p, (lang, _sha) in meta_map.items():
                if lang != pack.language_id:
                    continue
                try:
                    paths.resolve_target(repo.root, p)
                except paths.OutsideRepoError as exc:
                    if read_refusal is None:
                        read_refusal = {"path": p, "message": str(exc)}
                    continue
                out.append(p)
            return sorted(out)

        def _read_source(p: str) -> bytes | None:
            nonlocal read_refusal
            if p in sources:
                return sources[p]
            try:
                _, safe_path = paths.resolve_target(repo.root, p)
            except paths.OutsideRepoError as exc:
                read_refusal = {"path": p, "message": str(exc)}
                return None
            try:
                return fsio.contained_read(repo.root, p)
            except paths.OutsideRepoError as exc:
                read_refusal = {"path": p, "message": str(exc)}
                return None
            except OSError:
                return None

        def _outline(p: str) -> list[dict[str, Any]]:
            nonlocal read_refusal
            if p in outlines:
                return outlines[p]
            try:
                safe_rel, _ = paths.resolve_target(repo.root, p)
            except paths.OutsideRepoError as exc:
                read_refusal = {"path": p, "message": str(exc)}
                return []
            return _load_symbols(repo, safe_rel)

        ctx = RenameContext(rel, canonical_np, sym, sites, _pack_files, _read_source, _outline)
        extras = list(pack.extra_rename_uncertainty(ctx))
        if read_refusal is not None:
            return fail("outside_active_root", read_refusal["message"], path=read_refusal["path"])
        for u in extras:
            unc_map.setdefault(
                (u.file, u.start_byte),
                {"file": u.file, "start_byte": u.start_byte, "end_byte": u.end_byte, "reason": u.reason, "in_symbol": u.in_symbol},
            )

        uncertainty = [unc_map[k] for k in sorted(unc_map)]
        if uncertainty and strict:
            return fail("scope_uncertain", f"rename has {len(uncertainty)} uncertain occurrence(s); pass strict=False to proceed", path=rel, sites=sites, uncertainty=uncertainty)

        diff = "".join(tx_commit.unified_diff(f, sources[f], new_sources[f]) for f in sorted(new_sources))
        changed = sum(tx_commit.bytes_changed(sources[f], new_sources[f]) for f in sorted(new_sources))
        return _RenamePlan(
            rel, sites, uncertainty, diff, changed,
            {f: sources[f] for f in new_sources}, new_sources,
            {f: source_revisions[f] for f in new_sources},
            {"ok": True, "errors": [], "files": per_file_validation},
        ), None


def preview_rename(
    repo: Repo,
    path: str,
    name_path: str,
    new_name: str,
    revision: str | None = None,
    strict: bool = True,
    *,
    pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Preview a graph-checked cross-file symbol rename without writing to disk."""
    reg = plugins.registry() if pack_registry is None else pack_registry
    plan, err = _plan_rename(repo, path, name_path, new_name, revision, strict, reg, applied_key=False)
    if err is not None or plan is None:
        return err  # type: ignore[return-value]
    return {
        "ok": True, "path": plan.path, "sites": plan.sites,
        "uncertainty": plan.uncertainty, "diff": plan.diff,
        "bytes_changed": plan.bytes_changed, "candidates": [],
        "revisions": dict(plan.source_revisions),
        "validation": plan.validation,
    }


def apply_rename(
    repo: Repo,
    path: str,
    name_path: str,
    new_name: str,
    revision: str | None = None,
    strict: bool = True,
    *,
    check: bool = False,
    pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Apply a graph-checked cross-file symbol rename atomically."""
    reg = plugins.registry() if pack_registry is None else pack_registry
    base_gen = repo.store._gen
    epoch = repo.store.epoch
    plan, err = _plan_rename(repo, path, name_path, new_name, revision, strict, reg, applied_key=True)
    if err is not None or plan is None:
        return err  # type: ignore[return-value]
    plans = [
        PlannedWrite(f, plan.sources[f], plan.new_sources[f], expected_revision=plan.source_revisions[f])
        for f in sorted(plan.new_sources)
    ]
    return tx_commit.commit_plan(
        repo, plans, apply=True, check=check, pack_registry=reg,
        extra={"sites": plan.sites, "warnings": plan.uncertainty, "uncertainty": plan.uncertainty, "candidates": []},
        base_gen=base_gen,
        expected_epoch=epoch,
        read_paths=sorted(plan.sources),
        read_names={committer.leaf(name_path), new_name},
    )


__all__ = ["apply_rename", "preview_rename"]
