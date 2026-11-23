# Task 17 — multi-line body: try/except

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

In `source.py`, replace the body of `parse_int` with exactly this
try/except block (relative indentation as shown):

```python
try:
    return int(text)
except ValueError:
    return 0
```

Indentation must be correct and the final file must pass `validate`.
The signature and everything else in the file must stay byte-identical.
