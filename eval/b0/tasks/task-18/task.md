# Task 18 — preservation: decorated function

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

`source.py` has a decorated function `fib` (`@cache`). The fixture is
parsed, not executed — do NOT add an import for `cache` or touch the
decorator. Replace the body of `fib` with exactly (relative indentation
as shown):

```python
if n < 2:
    return n
return fib(n - 1) + fib(n - 2)
```

The decorator line and the signature must stay byte-identical (I1). The
final file must pass `validate`.
