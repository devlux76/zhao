# Task 04 — multi-line body: loop + accumulator

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

In `source.py`, replace the body of `total` with exactly this 3-line
loop + accumulator (relative indentation as shown; `replace_body`
re-indents it to the body's column):

```python
acc = 0
for i in range(n):
    acc += i
```

Indentation must be correct and the final file must pass `validate`.
The signature and everything else in the file must stay byte-identical.
