# Task 02 — routine replace

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

In `source.py`, change the function `greet` so it returns an uppercase
greeting. Replace its body with exactly:

```python
return "HI " + name.upper()
```

The signature and everything else in the file must stay byte-identical.
The final file must pass `validate`.
