"""M3.3 graph-checked cross-file rename (m3.md §3.3, §3.6).

Targets a definition plus ALL resolved USES sites (cross-file) through the
graph — never text search. Import sites are the SOURCE name of a resolving
binding (aliases untouched). Scope uncertainties (dynamic dispatch, getattr,
re-exports, shadowing) are collected over AFFECTED files only: strict (default)
refuses with the list, non-strict applies provable sites and carries warnings.
Elixir MODULE renames widen the scan to every indexed .ex/.exs file
(zhao.elixir_modrename, bug 2504510): an unresolvable module reference must
refuse, never report a silent partial rename.

The multi-file commit journals one pre-image per file under ONE batch_id,
writes each file atomically, re-verifies disk immediately before each write,
reindexes ONCE, and rolls back every already-written file from its pre-image
on a mid-batch failure. ``undo_batch`` in zhao.journal reverses the batch.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from pathlib import Path

from zhao import container_check
from zhao.dynamic_callers import possible_method_callers
from zhao.elixir_modrename import is_elixir_module, module_uncertainty
from zhao.graph import _rows
from zhao.indexer import index_repo  # top-level binding (spy convention, pinned)
from zhao.journal import Journal, atomic_write, mark_committed, open_repo_journal, record
from zhao.packs import CALL_REF_KIND, ExtractedRef, pack_for_path, parse_source
from zhao.read import Repo, indexed_outline, outline
from zhao.rename_sites import (
    ImportBinding,
    definition_range,
    enclosing_symbol,
    import_bindings,
    module_bound_names,
    reference_name_range,
    whole_word_ranges,
)
from zhao.resolve import resolve_ref
from zhao.write import (
    Validation,
    _bytes_changed,
    _candidates,
    _read_pre_image,
    _sha,
    _unified_diff,
    validate,
)

_USES_QUERY = (
    "MATCH (r:Ref)-[:USES]->(s:Symbol {id: $id}) "
    "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
    "RETURN r.file, r.start_byte, r.end_byte, r.target_name, enc.name_path"
)


@dataclass(frozen=True)
class RenamePreview:
    """Preview result (pinned shape, m3.md §3.3 "Resolved shapes")."""

    ok: bool
    error_code: str | None = None
    sites: list[dict] = field(default_factory=list)
    uncertainty: list[dict] = field(default_factory=list)
    new_sources: dict[str, bytes] = field(default_factory=dict)
    diff: str = ""
    bytes_changed: int = 0
    candidates: list[dict] = field(default_factory=list)
    source_revisions: dict[str, str] = field(default_factory=dict, repr=False)
    validation: Validation = field(default_factory=lambda: Validation(True, []))


@dataclass(frozen=True)
class RenameApply:
    """Apply result (pinned shape, m3.md §3.3 "Resolved shapes")."""

    applied: bool
    batch_id: str | None = None
    new_revisions: dict[str, str] = field(default_factory=dict)
    error_code: str | None = None
    sites: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    uncertainty: list[dict] = field(default_factory=list)
    diff: str = ""
    bytes_changed: int = 0
    candidates: list[dict] = field(default_factory=list)
    check: container_check.CheckResult | None = None
    validation: Validation = field(default_factory=lambda: Validation(True, []))


def _preview_refusal(
    code: str,
    *,
    sites: list[dict] | None = None,
    uncertainty: list[dict] | None = None,
    candidates: list[dict] | None = None,
    validation: Validation | None = None,
) -> RenamePreview:
    return RenamePreview(
        ok=False, error_code=code, sites=sites or [], uncertainty=uncertainty or [],
        validation=validation or Validation(True, []),
        candidates=candidates or [],
    )


def _apply_refusal(
    p: RenamePreview, code: str | None = None, check: container_check.CheckResult | None = None
) -> RenameApply:
    return RenameApply(
        applied=False, error_code=code or p.error_code, sites=p.sites, validation=p.validation,
        uncertainty=p.uncertainty, warnings=p.uncertainty, diff=p.diff,
        bytes_changed=p.bytes_changed, candidates=p.candidates, check=check,
    )


def _reverse_importers(g, start: str) -> set[str]:
    """Transitive reverse closure of IMPORTS edges from the definition file.

    Includes one-hop __init__ re-exporters and their consumers (the re-export
    corpus: mod.py <- __init__.py <- user.py), so resolving import bindings
    are discovered without scanning unrelated files.
    """
    seen: set[str] = set()
    frontier = [start]
    while frontier:
        rows = _rows(
            g, "MATCH (f:File)-[:IMPORTS]->(t:File {path: $p}) RETURN f.path",
            {"p": frontier.pop()},
        )
        for (f,) in rows:
            if f not in seen:
                seen.add(f)
                frontier.append(f)
    return seen


def _binding_resolves(repo: Repo, b: ImportBinding, target_id: int) -> bool:
    """True iff a call to this binding's bound name resolves to the target.

    A synthetic module-level call ref at the import's offset drives the SAME
    resolver (rule 1 / rule 2 / one-hop __init__ re-export) the graph used —
    so an aliased import or an absolute re-export binding is recognised
    exactly when the stored graph resolves it.
    """
    ref = ExtractedRef(
        b.bound_name, CALL_REF_KIND, b.start_byte,
        b.start_byte + len(b.bound_name.encode("utf-8")), None,
    )
    return resolve_ref(repo.graph, b.file, ref) == target_id


def _multi_target_token(g, file: str, sb: int, eb: int) -> bool:
    """True when refs over ONE exact span resolve to 2+ distinct symbols.

    Elixir ``defdelegate foo(x), to: Target`` (no ``as:``) names the delegate
    AND calls ``Target.foo`` with the same token: the clause-head ref resolves
    to ``Mod/foo/arity``, the delegate edge to ``Target/foo/arity`` (bug
    6de908c). Rewriting that token for either rename silently breaks the other
    side (renaming the target renames the facade function; renaming the
    delegate retargets the call), so such a token is never a provable site.
    Ordinary call refs span the whole call node and share it with nothing, so
    the check cannot fire elsewhere.
    """
    rows = _rows(
        g,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE r.file = $f "
        "AND r.start_byte = $sb AND r.end_byte = $eb RETURN DISTINCT s.id",
        {"f": file, "sb": sb, "eb": eb},
    )
    return len({r[0] for r in rows}) > 1


def _splice_sites(source: bytes, sites: list[dict], new_name: str) -> bytes:
    """Independent reverse-offset splice at pinned identifier ranges."""
    out = source
    new = new_name.encode("utf-8")
    for s in sorted(sites, key=lambda s: s["start_byte"], reverse=True):
        out = out[: s["start_byte"]] + new + out[s["end_byte"] :]
    return out


def _diff_all(sources: dict[str, bytes], new_sources: dict[str, bytes]) -> str:
    return "".join(_unified_diff(f, sources[f], new_sources[f]) for f in sorted(new_sources))


def _rename_identifier(name_path: str) -> str:
    """Identifier a rename rewrites.

    A function symbol is ``Module/name/arity``: a name_path whose last
    ``/``-segment is all digits carries an arity, so the identifier is the
    second-to-last segment (``Keeper/note/2`` -> ``note``). Any other
    name_path renames its last segment — Python/TS/Go identifiers cannot be
    all digits, so their behavior is provably identical.
    """
    parts = name_path.split("/")
    if len(parts) >= 3 and parts[-1].isdigit():
        return parts[-2]
    return parts[-1]


def _collision(
    repo: Repo,
    path: str,
    name_path: str,
    new_name: str,
    sources: dict[str, bytes],
    affected: set[str],
    imports: list[ImportBinding],
) -> bool:
    """Same-scope def-file symbol + caller module-scope new_name bindings."""
    parts = name_path.split("/")
    if len(parts) >= 3 and parts[-1].isdigit():
        # Module/name/arity: the new name_path keeps scope + arity
        # (Keeper/note/2 renamed to record -> Keeper/record/2).
        scope = "/".join(parts[:-2])
        new_np = f"{scope}/{new_name}/{parts[-1]}" if scope else f"{new_name}/{parts[-1]}"
    else:
        scope = name_path.rsplit("/", 1)[0] if "/" in name_path else ""
        new_np = f"{scope}/{new_name}" if scope else new_name
    if any(s["name_path"] == new_np for s in outline(repo, path)):
        return True
    if scope:  # caller-scope rule applies to module-level targets only
        return False
    for f in affected:
        if f == path:
            continue
        bound = module_bound_names(f, sources[f], [b for b in imports if b.file == f])
        if new_name in bound:
            return True
    return False


def _uncertainty(
    sources: dict[str, bytes],
    affected: set[str],
    sites: list[dict],
    imports: list[ImportBinding],
    outlines: dict[str, list[dict]],
    old: str,
) -> list[dict]:
    """Conservative scan over affected files: every old-name occurrence that
    is NOT a provable site is uncertainty; re-export bindings are flagged too
    even though they are renamed under non-strict (m3.md §3.3 P2).
    """
    by_file: dict[str, list[tuple[int, int]]] = {}
    for s in sites:
        by_file.setdefault(s["file"], []).append((s["start_byte"], s["end_byte"]))
    reexports = {
        (b.file, b.start_byte, b.end_byte)
        for b in imports
        if b.module.startswith(".") and not b.module.startswith("..")
    }
    out: list[dict] = []
    for f in sorted(affected):
        syms = outlines.get(f, [])
        for sb, eb in whole_word_ranges(sources[f], old):
            # overlap counts: an Elixir segment site (``Inner`` of
            # ``Outer.Inner``) covers the dotted occurrence it rewrites;
            # sites elsewhere hold old's exact bytes, so equality is implied
            if any(a < eb and sb < b for a, b in by_file.get(f, ())):
                continue
            out.append({
                "file": f, "in_symbol": enclosing_symbol(sb, syms),
                "reason": "unresolved_occurrence", "start_byte": sb, "end_byte": eb,
            })
        for rf, rs, re_ in sorted(reexports):
            if rf == f:
                out.append({
                    "file": f, "in_symbol": enclosing_symbol(rs, syms),
                    "reason": "reexport_binding", "start_byte": rs, "end_byte": re_,
                })
    return sorted(out, key=lambda u: (u["file"], u["start_byte"]))


def preview_rename(
    repo: Repo,
    path: str,
    name_path: str,
    new_name: str,
    revision: str | None = None,
    strict: bool = True,
) -> RenamePreview:
    """Resolve target + all affected sites, validate, gate; never mutates."""
    indexed_revision, syms = indexed_outline(repo, path)
    if indexed_revision is None:
        return _preview_refusal("unindexed_file")

    matches = [s for s in syms if s["name_path"] == name_path]
    candidates = _candidates(path, matches)
    src = _read_pre_image(repo.root / path)
    if src is None or _sha(src) != indexed_revision:
        return _preview_refusal("stale_revision", candidates=candidates)
    if not matches:
        return _preview_refusal("unknown_target")
    if len(matches) > 1:
        return _preview_refusal("ambiguous_target", candidates=candidates)
    if revision not in (None, indexed_revision):
        return _preview_refusal("stale_revision", candidates=candidates)
    if matches[0].get("kind") in ("route", "test"):
        # a route block / test literal has no name identifier to rename
        return _preview_refusal("unknown_target")

    sources = {path: src}
    source_revisions = {path: indexed_revision}
    sym = matches[0]
    old = _rename_identifier(name_path)
    old_b = old.encode("utf-8")
    target_id = sym["id"]

    # Resolved callers: exact USES edges to the target symbol id (never a
    # text search; never the broader last-segment match of read.uses).
    use_rows = _rows(repo.graph, _USES_QUERY, {"id": target_id})
    use_files = {r[0] for r in use_rows}
    # Resolving import bindings, including one-hop __init__ re-exporters.
    outlines: dict[str, list[dict]] = {path: syms}
    candidate_files = {path} | use_files | _reverse_importers(repo.graph, path)
    imports: list[ImportBinding] = []
    for f in sorted(candidate_files):
        if f != path:
            stored, fsyms = indexed_outline(repo, f)
            disk = _read_pre_image(repo.root / f)
            if disk is None or stored != _sha(disk):
                return _preview_refusal("stale_revision", candidates=candidates)
            sources[f], outlines[f] = disk, fsyms
            source_revisions[f] = stored
        for b in import_bindings(f, sources[f], outlines[f]):
            if b.source_name == old and _binding_resolves(repo, b, target_id):
                imports.append(b)

    affected = {path} | use_files | {b.file for b in imports}
    trees = {f: parse_source(pack_for_path(f), f, sources[f]) for f in use_files}
    ds, de = definition_range(src, path, sym, old)
    own = src[ds:de]  # what the definition itself writes: segment choice, #2504510
    use_sites: list[dict] = []
    for f, sb, eb, _tn, _enc in use_rows:
        rng = reference_name_range(pack_for_path(f), trees[f], sb, eb, old_b, own)
        if rng is None:
            continue
        if _multi_target_token(repo.graph, f, sb, eb):
            # defdelegate name token: rewriting it renames the facade
            # function as well. Drop the site; _uncertainty's word scan
            # flags the uncovered occurrence.
            continue
        use_sites.append({"file": f, "start_byte": rng[0], "end_byte": rng[1], "kind": "use"})

    site_map: dict[tuple[str, int, int], str] = {}
    for s in use_sites:
        site_map[(s["file"], s["start_byte"], s["end_byte"])] = "use"
    for b in imports:
        site_map[(b.file, b.start_byte, b.end_byte)] = "import"
    # The definition wins a coinciding range (an Elixir clause-head ref is a
    # USES site that covers the first clause's name identifier; Python/TS/Go
    # definition ranges never coincide with a use/import, so their kinds are
    # unchanged).
    site_map[(path, ds, de)] = "definition"
    sites = [
        {"file": f, "start_byte": sb, "end_byte": eb, "kind": kind}
        for (f, sb, eb), kind in sorted(site_map.items())
    ]

    # I5: whole-file validation of EVERY new source (keywords ⇒ syntax_rejected).
    new_sources: dict[str, bytes] = {}
    validation = Validation(True, [])
    for f in sorted(affected):
        fsites = [s for s in sites if s["file"] == f]
        new_sources[f] = _splice_sites(sources[f], fsites, new_name)
        checked_validation = validate(new_sources[f], f, root=repo.root)
        if checked_validation.python is not None:
            validation = checked_validation
        if not checked_validation.ok:
            return _preview_refusal(checked_validation.error_code or "syntax_rejected",
                                    sites=sites, candidates=candidates, validation=checked_validation)

    if _collision(repo, path, name_path, new_name, sources, affected, imports):
        return _preview_refusal("collision", sites=sites, candidates=candidates)

    uncertainty = _uncertainty(sources, affected, sites, imports, outlines, old)
    if _multi_target_token(repo.graph, path, ds, de):
        # The definition token doubles as a resolved call to another symbol
        # (``defdelegate foo(x), to: Target`` -> Target/foo/1, bug 6de908c):
        # renaming the definition rewrites that call too and silently
        # retargets the delegation — uncertainty, never a silent write.
        uncertainty = sorted(
            uncertainty + [{
                "file": path, "in_symbol": enclosing_symbol(ds, syms),
                "reason": "delegate_definition_token", "start_byte": ds, "end_byte": de,
            }],
            key=lambda u: (u["file"], u["start_byte"]),
        )
    if is_elixir_module(path, sym):
        # bug 2504510: module references can exist in files resolution never
        # reached — scan the whole Elixir corpus, never report a silent
        # partial rename.
        seen = {(u["file"], u["start_byte"]) for u in uncertainty}
        uncertainty = sorted(
            uncertainty + [u for u in module_uncertainty(repo, name_path, sites)
                           if (u["file"], u["start_byte"]) not in seen],
            key=lambda u: (u["file"], u["start_byte"]),
        )
    # #153: obj.method() calls never resolve; each may call this method and
    # would keep the OLD name. Uncertainty, never a silent partial rename.
    dyn = [
        {"file": c["file"], "in_symbol": c["in_symbol"], "reason": "possible_method_call",
         "start_byte": c["start_byte"], "end_byte": c["end_byte"]}
        for c in possible_method_callers(repo, path, name_path)
        if not any(u["file"] == c["file"] and c["start_byte"] <= u["start_byte"] < c["end_byte"]
                   for u in uncertainty)
    ]
    if dyn:
        uncertainty = sorted(uncertainty + dyn, key=lambda u: (u["file"], u["start_byte"]))
    if uncertainty and strict:
        return _preview_refusal(
            "scope_uncertain", sites=sites, uncertainty=uncertainty, candidates=candidates
        )

    return RenamePreview(
        ok=True, error_code=None, sites=sites, uncertainty=uncertainty, validation=validation,
        new_sources=new_sources, diff=_diff_all(sources, new_sources),
        bytes_changed=sum(_bytes_changed(sources[f], b) for f, b in new_sources.items()),
        candidates=[],
        source_revisions={f: source_revisions[f] for f in new_sources},
    )


def apply_rename(
    repo: Repo,
    path: str,
    name_path: str,
    new_name: str,
    revision: str | None = None,
    strict: bool = True,
    *,
    check: bool = False,
) -> RenameApply:
    """Preview, re-verify every file, then the all-or-nothing batch commit."""
    p = preview_rename(repo, path, name_path, new_name, revision, strict)
    if not p.ok:
        return _apply_refusal(p)

    original: dict[str, bytes] = {}
    for f, digest in p.source_revisions.items():
        disk = _read_pre_image(repo.root / f)
        if disk is None or _sha(disk) != digest:
            return _apply_refusal(p, "stale_revision")
        original[f] = disk

    checked = None
    if check:
        checked = container_check.check_repo(repo.root, p.new_sources, p.new_sources)
        if not checked.ok:
            return _apply_refusal(p, "check_failed", checked)
        if any(_read_pre_image(repo.root / f) != pre for f, pre in original.items()):
            return _apply_refusal(p, "stale_revision", checked)

    batch_id = uuid.uuid4().hex
    j: Journal = open_repo_journal(Path(repo.graph.db.database_path))
    pre_images: dict[str, bytes] = {}
    written: list[str] = []
    try:
        for f in sorted(original):
            pre = original[f]
            pre_images[f] = pre
            record(j, batch_id, f, pre, _sha(pre), _sha(p.new_sources[f]),
                   check_digests=checked.digests if checked else None)
            atomic_write(repo.root / f, p.new_sources[f])
            written.append(f)
        mark_committed(j, batch_id)
    except OSError:
        # Roll back only files that actually landed (the failing file never
        # reached os.replace). Reverse order; one reindex restores graph truth.
        for f in reversed(written):
            atomic_write(repo.root / f, pre_images[f])
        j.conn.execute("DELETE FROM undo_entries WHERE batch_id = ?", (batch_id,))
        j.conn.commit()
        j.conn.close()
        index_repo(repo.root, repo.graph)
        return RenameApply(applied=False, error_code="write_failed", sites=p.sites, validation=p.validation,
                           uncertainty=p.uncertainty, diff=p.diff,
                           bytes_changed=p.bytes_changed, candidates=p.candidates, check=checked)

    index_repo(repo.root, repo.graph)  # ONE reindex for the whole batch
    j.conn.close()
    return RenameApply(
        applied=True, batch_id=batch_id, validation=p.validation,
        new_revisions={f: _sha(b) for f, b in p.new_sources.items()},
        error_code=None, sites=p.sites, warnings=p.uncertainty,
        uncertainty=p.uncertainty, diff=p.diff, bytes_changed=p.bytes_changed,
        candidates=p.candidates, check=checked,
    )
