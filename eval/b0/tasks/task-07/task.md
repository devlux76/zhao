# Task 07 — preservation: comments around the target

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

`source.py` has a comment above `def bump` and a trailing comment after
its body. Replace the body of `bump` with exactly:

```python
return x + 2
```

Both comments must remain byte-identical (I1). The final file must pass
`validate`.
