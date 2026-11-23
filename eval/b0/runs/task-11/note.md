# Task 11 — REFUSED (ambiguous target)

Requested change: make `dup` return 42.

`find_function(tree, "dup")` raised `AmbiguousTarget`: 2 top-level definitions named 'dup'

source.py contains two top-level definitions named `dup` (lines 1-2 returning 1, lines 4-5 returning 2). The task cannot say which one to edit, and the surface offers no way to disambiguate. Per the task rules we refuse rather than silently pick one. No `replace_body` call was attempted.

final.py is byte-identical to source.py.
