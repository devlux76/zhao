# Task 15 — sequencing: edit, validate, edit again

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

Apply TWO edits to the SAME function `step` in `source.py`, in order:

1. Replace its body with exactly:

   ```python
   return x + 1
   ```

2. Call `validate` on the result (it must be ok).

3. Then replace the body of `step` again with exactly:

   ```python
   return x + 2
   ```

The final file must equal the second edit's post-image, each step must
preserve I1, and the final file must pass `validate`.
