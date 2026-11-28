"""Elixir module rename safety scan (bug 2504510, core side).

The pack extracts module references (zhao.packs.elixir_modrefs), but a
strict module rename must ALSO refuse when it cannot prove a site: the
module file may sit off every conventional path (rule 2 never resolves), a
grouped ``alias P.{A, B}`` member or a rebound short name is not a site, and
occurrences inside strings/comments/docs are never sites. So for module
renames the uncertainty scan runs over EVERY indexed Elixir file: each
whole-word occurrence of the module name_path and of its last segment that
no rename site covers is scope uncertainty. Over-flagging is acceptable,
under-flagging is the silent partial rename this bug is about (m3.md §3.3
P2). Undo/journal stay untouched: a refusal writes nothing.
"""

from __future__ import annotations

from zhao.graph import _rows
from zhao.read import Repo, outline
from zhao.rename_sites import enclosing_symbol, whole_word_ranges
from zhao.write import _read_pre_image

_EXTS = (".ex", ".exs")
_MODULE_KIND = "module"


def is_elixir_module(path: str, sym: dict) -> bool:
    """The rename target is an Elixir defmodule symbol."""
    return path.endswith(_EXTS) and sym.get("kind") == _MODULE_KIND


def module_scan_words(name_path: str) -> tuple[str, ...]:
    """Whole-word scan words: the full dotted name_path, then its LAST
    segment (``Outer.Inner`` covers dotted tokens, ``Inner`` covers the
    implicit short alias and any rebound binding)."""
    words = [name_path]
    last = name_path.rsplit(".", 1)[-1]
    if last != name_path:
        words.append(last)
    return tuple(words)


def elixir_files(repo: Repo) -> list[str]:
    rows = _rows(repo.graph, "MATCH (f:File) RETURN f.path", {})
    return sorted(p for (p,) in rows if p.endswith(_EXTS))


def module_uncertainty(repo: Repo, name_path: str, sites: list[dict]) -> list[dict]:
    """Whole-word module-name occurrences in indexed Elixir files that no
    rename site covers (overlap counts: segment sites cover their token)."""
    covered: dict[str, list[tuple[int, int]]] = {}
    for s in sites:
        covered.setdefault(s["file"], []).append((s["start_byte"], s["end_byte"]))
    out: list[dict] = []
    for f in elixir_files(repo):
        src = _read_pre_image(repo.root / f)
        if src is None:
            continue  # indexed file gone from disk: rename would refuse stale
        spans = covered.get(f, [])
        reported: list[tuple[int, int]] = []
        syms: list[dict] | None = None
        for word in module_scan_words(name_path):
            for sb, eb in whole_word_ranges(src, word):
                if any(a < eb and sb < b for a, b in spans):
                    continue  # a rename site rewrites these bytes
                if any(a <= sb and eb <= b for a, b in reported):
                    continue  # the wider dotted match already reported it
                if syms is None:
                    syms = outline(repo, f)
                reported.append((sb, eb))
                out.append({
                    "file": f, "in_symbol": enclosing_symbol(sb, syms),
                    "reason": "unresolved_module_occurrence",
                    "start_byte": sb, "end_byte": eb,
                })
    return sorted(out, key=lambda u: (u["file"], u["start_byte"]))
