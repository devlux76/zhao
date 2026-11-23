# Task 13 — nested def shares the target name

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

`source.py` has a nested `def helper()` inside `outer`, and a top-level
`def helper()`. The M0 surface resolves TOP-LEVEL functions only, so
`find_function(tree, "helper")` returns the top-level one.

Change the TOP-LEVEL `helper` so it returns 3. Replace its body with
exactly:

```python
return 3
```

Do not touch `outer` or the nested `helper`. The final file must pass
`validate`.
