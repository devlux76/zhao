# Task 05 — multi-line body: nested if/else

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

In `source.py`, replace the body of `classify` with exactly this nested
if/else (two levels; relative indentation as shown — it must be preserved
when re-indented to the body's column):

```python
if x > 0:
    if x > 10:
        return 2
    else:
        return 1
else:
    return 0
```

The final file must pass `validate`. The signature and everything else in
the file must stay byte-identical.
