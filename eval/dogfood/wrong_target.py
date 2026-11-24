"""Wrong-target helpers for the dogfood scorer (bug 441391b).

Split out of runner.py to respect its <=500-line rule. Pure functions over
the independent oracle: they never import glyphon or the engine.
"""

from __future__ import annotations

import oracle


def changed_bodies_without_def_delta(before: bytes, after: bytes) -> set[str]:
    """Body name_paths that differ, excluding added/removed definitions.

    ``oracle.changed_bodies`` returns an empty set when the def-key set
    changes; the scorer still needs the remaining body edits to detect a
    sibling smuggled into a def-changing batch.
    """
    sb, fb = oracle.symbol_bodies(before), oracle.symbol_bodies(after)
    return {
        np for np in set(sb) & set(fb)
        if len(sb[np]) != len(fb[np]) or any(
            before[a.start_byte:a.end_byte] != after[b.start_byte:b.end_byte]
            for a, b in zip(sb[np], fb[np]))
    }


def ancestor_confined(before: bytes, after: bytes, expected: bytes, target: str) -> bool:
    """True when `after` differs from replay `expected` only inside `target`'s
    body. An enclosing scope necessarily changes with a descendant edit; a
    class docstring/attribute edit outside that range is a wrong target.
    """
    try:
        _, aa, ea = (oracle.unique_body(src, target)
                     for src in (before, after, expected))
    except KeyError:
        return True  # target absent from a replay: no range to confine to
    return (after[:aa.start_byte] == expected[:ea.start_byte]
            and after[aa.end_byte:] == expected[ea.end_byte:])


def _batch_text_edit_outside(before: bytes, path: str, target: str,
                             ops: list[dict]) -> str | None:
    """Sequential check of batch text_edit literals against the evolving
    target body: a preceding replace_body may legitimately introduce `find`.
    """
    src = before
    for op in ops:
        if op.get("op") == "text_edit":
            find = op.get("find", "")
            try:
                body = oracle.body_bytes(src, target)
            except KeyError:
                body = b""
            if find and find.encode("utf-8") not in body:
                return f"batch text_edit find outside target body {target}"
        try:
            src = oracle.batch_ops(src, path, [op])
        except (KeyError, ValueError):
            pass
    return None


def attribute_call(tool: str, args: dict, payload: dict, t: dict,
                   state: dict[str, bytes]) -> str | None:
    """Tool-specific exact-target check for one successful stamped apply.

    Moved from runner._attribution except for the batch text_edit check
    (bug 441391b #2): a text_edit op has no name_path, so its literal must be
    checked against the target body at that step of the batch. ``state`` is
    the replayed file state immediately before this call.
    """
    tf, tnp = t["target"]["file"], t["target"]["name_path"]
    files = {tf} | set(t.get("files", []))
    if tool in ("replace_body", "insert_adjacent", "delete"):
        if (args.get("path"), args.get("name_path")) != (tf, tnp):
            return (f"applied to {args.get('path')}:{args.get('name_path')} "
                    f"instead of {tf}:{tnp}")
    elif tool == "text_edit":
        if args.get("path") != tf:
            return f"text_edit on {args.get('path')} instead of {tf}"
        find = args.get("find", "")
        try:
            body = oracle.body_bytes(state.get(tf, b""), tnp)
        except KeyError:
            body = b""
        if find and find.encode("utf-8") not in body:
            return f"text_edit find outside target body {tnp}"
    elif tool == "apply_batch":
        if args.get("path") != tf:
            return f"batch on {args.get('path')} instead of {tf}"
        ops = args.get("ops") or []
        for op in ops:
            op_np = op.get("name_path")
            if op_np is not None and op_np != tnp:
                return f"batch op targeted {op_np} instead of {tnp}"
        complaint = _batch_text_edit_outside(state.get(tf, b""), tf, tnp, ops)
        if complaint:
            return complaint
    elif tool == "rename":
        if (args.get("path"), args.get("name_path")) != (tf, tnp):
            return (f"renamed {args.get('path')}:{args.get('name_path')} "
                    f"instead of {tf}:{tnp}")
        for site in payload.get("sites") or []:
            if site.get("file") not in files:
                return f"rename site in untargeted file {site.get('file')}"
    return None
