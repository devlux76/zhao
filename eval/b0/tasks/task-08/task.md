# Task 08 — preservation: CRLF line endings

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

`source.py` uses CRLF (`\r\n`) line endings everywhere. Replace the body
of `double` with exactly:

```python
return x * 3
```

The result must keep CRLF everywhere — no bare LF may appear in the file.
The final file must pass `validate`.
