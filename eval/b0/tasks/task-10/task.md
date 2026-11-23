# Task 10 — preservation: tab indentation

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

`source.py` is indented with TABS, not spaces. Replace the body of
`tally` with exactly (relative indentation shown with tabs; call
`replace_body` with `indent="\t"` so continuation lines are re-indented
with tabs):

```python
if x:
	return 2
return 0
```

The tab indentation of the surrounding code must stay intact (I1). The
final file must pass `validate`.
