# Task 20 — sequencing: edit the middle of three functions

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

`source.py` defines three functions: `alpha`, `beta`, `gamma`. Edit ONLY
the middle one: replace the body of `beta` with exactly:

```python
return x * 2
```

`alpha` and `gamma` must remain byte-identical (I1). The final file must
pass `validate`.
