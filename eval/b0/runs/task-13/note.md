Applied: replaced top-level `helper` body with `return 3` via replace_body.
Nested `helper` inside `outer` and `outer` itself untouched (I1 byte checks passed).
validate(out).ok == True.
