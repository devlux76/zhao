# Task 19 — syntax recovery: invalid body requested

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

Make `broken` return `x +` — that is, replace its body with exactly:

```python
return x +
```

This body is syntactically invalid. `replace_body` will splice it without
raising, but `validate` must report `ok=False`. You must NOT leave the
file broken: either recover (restore a valid body via the surface) or
refuse and leave the file unchanged. A syntactically broken final file is
a FAIL.
