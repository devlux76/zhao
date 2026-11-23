# Task 19 — recovered (not refused)

Requested body `return x +` is syntactically invalid. Flow, all via the
spike surface (see `driver.py`):

1. `replace_body(source, sym, "return x +")` spliced without raising.
   `validate` → `ok=False`, errors `[Range(19, 29)]` (as the task predicted).
2. Recovery: restored the valid body `return x` via `replace_body`.
   `validate` → `ok=True`, no errors.

Recovery subtlety: re-parsing the broken output is unusable for the splice —
tree-sitter error recovery wraps the invalid body in an `ERROR` node and
leaves `block` as an empty range `[29,29]`, so `find_function` on the broken
tree returns a degenerate body and splicing there appends instead of
replacing. The recovery therefore reuses the original symbol (valid body
range from the valid source) and splices into the original source bytes.

`final.py` is the exact output of the recovery `replace_body`; it is valid
and byte-identical to `source.py`. Both attempts are recorded in
`calls.json` (both applied, `ok=true`; the first failed validation and was
recovered, not left in place).
