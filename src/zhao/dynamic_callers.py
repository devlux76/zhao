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

from zhao.graph import _rows
from zhao.packs import ATTRIBUTE_REF_KIND
from zhao.read import Repo, indexed_outline


def method_symbol(repo: Repo, path: str, name_path: str) -> dict | None:
    """The indexed symbol when ``name_path`` is a method (kind "method"), else None."""
    _rev, syms = indexed_outline(repo, path)
    for s in syms:
        if s["name_path"] == name_path and s.get("kind") == "method":
            return s
    return None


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
    for f, tn, sb, eb, enc in rows:
        if f == path and sym["start_byte"] <= sb < sym["end_byte"]:
            continue  # recursion inside the method itself goes with it
        out.append({
            "file": f, "in_symbol": enc, "start_byte": sb, "end_byte": eb,
            "target_name": tn, "possible": True,
        })
    return sorted(out, key=lambda c: (c["file"], c["start_byte"]))
