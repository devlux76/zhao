"""Possible callers of a METHOD through dynamic dispatch (v1 usage audit, #153).

``obj.method()`` cannot be resolved statically, so the graph has no edge from
such a call to ``Class/method``. Deleting or renaming a method therefore used
to look caller-free while every ``obj.method()`` call site broke silently.

This module lists the unresolved attribute calls whose LAST segment is the
method's name. It over-approximates on purpose (``a.run()`` may be another
class's ``run``): delete refuses ``has_callers`` with these marked
``possible: true``, and rename reports them as uncertainty (strict refuses).
"""

from __future__ import annotations

from zhao.graph import _rows, file_meta_map
from zhao.packs import ATTRIBUTE_REF_KIND
from zhao.read import Repo, indexed_outline
from zhao.resolve_analysis import _analysis_for
from zhao.resolve_attr import _bound_names


def method_symbol(repo: Repo, path: str, name_path: str) -> dict | None:
    """The indexed symbol when ``name_path`` is a method (kind "method"), else None."""
    _rev, syms = indexed_outline(repo, path)
    for s in syms:
        if s["name_path"] == name_path and s.get("kind") == "method":
            return s
    return None


def _import_bound_names(repo: Repo, path: str, cache: dict[str, set[str]]) -> set[str]:
    """Names bound by import statements in ``path`` (memoized per call).

    ``import a.b`` / ``import a.b as z`` bind ``a`` / ``z``; ``from p import x
    as y`` binds ``y``. Those qualifiers are modules, so ``q.f()`` is a module
    attribute call, not dynamic method dispatch."""
    if path not in cache:
        meta = file_meta_map(repo.graph).get(path)
        analysis = (
            _analysis_for(repo.graph, path, meta[0], meta[1])
            if meta is not None
            else None
        )
        cache[path] = (
            {n for _sb, _eb, imp in analysis.import_sites for n in _bound_names(imp)}
            if analysis is not None
            else set()
        )
    return cache[path]


def possible_method_callers(repo: Repo, path: str, name_path: str) -> list[dict]:
    """Unresolved ``<expr>.<leaf>(...)`` calls anywhere in the repo, outside
    the method's own body; [] when name_path is not a method."""
    sym = method_symbol(repo, path, name_path)
    if sym is None:
        return []
    leaf = name_path.rsplit("/", 1)[-1]
    rows = _rows(
        repo.graph,
        "MATCH (r:Ref) WHERE r.kind = $attr AND r.resolved = false "
        "AND r.target_name ENDS WITH $suffix AND NOT (r)-[:USES]->(:Symbol) "
        "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
        "RETURN r.file, r.target_name, r.start_byte, r.end_byte, enc.name_path",
        {"attr": ATTRIBUTE_REF_KIND, "suffix": "." + leaf},
    )
    out = []
    imported: dict[str, set[str]] = {}
    for f, tn, sb, eb, enc in rows:
        if f == path and sym["start_byte"] <= sb < sym["end_byte"]:
            continue  # recursion inside the method itself goes with it
        qualifier = tn.split(".", 1)[0]
        head = qualifier[:1]
        if head in ("'", '"') or head.isdigit():
            continue  # a literal / number qualifier is not an object
        if f.endswith(".py") and qualifier in _import_bound_names(repo, f, imported):
            continue  # module attribute call (`subprocess.run`, `path.join`)
        out.append({
            "file": f, "in_symbol": enc, "start_byte": sb, "end_byte": eb,
            "target_name": tn, "possible": True,
        })
    return sorted(out, key=lambda c: (c["file"], c["start_byte"]))
