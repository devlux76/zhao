# Task 06 — comprehension to explicit loop

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

In `source.py`, the body of `squares` uses a list comprehension. Replace
it with an explicit loop, exactly (relative indentation as shown):

```python
out = []
for n in nums:
    out.append(n * n)
return out
```

The final file must pass `validate`. The signature and everything else in
the file must stay byte-identical.
