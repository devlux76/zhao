# Task 14 — sequencing: two edits, offsets shift

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

Apply TWO edits to `source.py`, in this order:

1. Replace the body of `first` with exactly:

   ```python
   return x + 10
   ```

2. Then replace the body of `second` with exactly:

   ```python
   return x + 20
   ```

The first edit changes the file length, so the second target must be
resolved AFTER the first splice (re-parse / re-find on the current bytes;
never reuse stale byte offsets). Both edits must preserve I1, and the
final file must pass `validate`.
