# Task 09 — preservation: UTF-8 emoji outside the target

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

`source.py` is UTF-8; `banner` contains an emoji (🚀) in a string literal.
Do NOT touch `banner`. Replace the body of `incr` with exactly:

```python
return x + 2
```

The emoji bytes (and every other byte outside `incr`'s body) must remain
intact (I1). The final file must pass `validate`.
