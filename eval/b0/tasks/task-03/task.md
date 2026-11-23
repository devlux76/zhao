# Task 03 — routine replace, docstring stays

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

In `source.py`, change the function `scale` so it scales by 3 instead of 2.
The docstring is part of the body: you MUST keep it byte-identical. Replace
the body with exactly (docstring line first, then the new return):

```python
"""Return x scaled by a fixed factor."""
return x * 3
```

The signature and everything else in the file must stay byte-identical.
The final file must pass `validate`.
