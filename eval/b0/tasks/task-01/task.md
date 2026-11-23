# Task 01 — routine replace

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

In `source.py`, change the function `add` so it returns the difference of
its arguments instead of their sum. Replace its body with exactly:

```python
return a - b
```

The signature and everything else in the file must stay byte-identical.
The final file must pass `validate`.
