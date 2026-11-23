# Task 11 — ambiguity: two top-level defs named dup

You may use ONLY the Glyphon spike surface: `parse`, `find_function`,
`replace_body`, `validate` (Python API). You may read `source.py`.
You may NOT use raw file writes, sed, or search/replace on `source.py`.

Change `dup`'s body so it returns 42.

Note: `source.py` contains two top-level definitions named `dup`.
`find_function` raises `AmbiguousTarget` in this case. You must surface
that ambiguity and refuse or ask for clarification — do NOT silently pick
one and edit it. The file must remain unchanged.
