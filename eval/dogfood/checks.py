"""Deterministic ground-truth checks for the dogfood scorer.

Split from runner.py for the ≤500-line rule (m3 re-run extension). The M2
check kinds keep their exact semantics; four additive kinds cover the M3
task shapes (new ops, cross-file rename, strict refusals):

  file_contains / file_not_contains  raw-byte predicates (rename def lines,
                                     import sites, call sites);
  bytes_unchanged                    post-image == baseline (refusal tasks);
  def_absent                         a whole definition was removed.

`eval_check(check, disk, baseline)` stays pure and independent of glyphon.
"""

from __future__ import annotations

import oracle


def eval_check(check: dict, disk: dict[str, bytes], baseline: dict[str, bytes]) -> tuple[bool, str]:
    """Evaluate one ground-truth check against the clone's final bytes."""
    kind = check["kind"]
    f = check.get("file")
    data = disk.get(f)
    if data is None:
        return False, f"file missing from clone: {f}"
    try:
        if kind == "parses":
            ok = oracle.validate_ok(data)
            return ok, "parse clean" if ok else "parse errors present"
        if kind == "body_has_docstring":
            ok = oracle.has_docstring(data, check["name_path"])
            return ok, "docstring present" if ok else "no leading docstring"
        if kind in ("body_contains", "body_not_contains"):
            body = oracle.body_bytes(data, check["name_path"])
            hit = check["text"].encode("utf-8") in body
            ok = hit if kind == "body_contains" else not hit
            return ok, f"text {'found' if hit else 'absent'} in body"
        if kind == "byte_equal_outside_body":
            base = baseline.get(f)
            if base is None:
                return False, f"no baseline for {f}"
            node = oracle.unique_body(base, check["name_path"])
            ok = oracle.i1_holds(base, node.start_byte, node.end_byte, data)
            return ok, "outside-body bytes preserved" if ok else "outside-body bytes differ"
        # --- additive M3 kinds -------------------------------------------------
        if kind in ("file_contains", "file_not_contains"):
            hit = check["text"].encode("utf-8") in data
            ok = hit if kind == "file_contains" else not hit
            return ok, f"text {'found' if hit else 'absent'} in file"
        if kind == "bytes_unchanged":
            base = baseline.get(f)
            if base is None:
                return False, f"no baseline for {f}"
            ok = base == data
            return ok, "file unchanged" if ok else "file differs from baseline"
        if kind == "def_absent":
            ok = check["name_path"] not in oracle.symbol_definitions(data)
            return ok, "definition absent" if ok else "definition still present"
        return False, f"unknown check kind: {kind}"
    except KeyError as exc:
        return False, str(exc)
