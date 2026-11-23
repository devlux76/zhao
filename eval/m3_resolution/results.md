# M3.1 Extended Resolution Gate — Results (RED, pre-implementation)

Spec: [../../docs/specs/m3.md](../../docs/specs/m3.md) §3.1 ·
[../../docs/specs/m3-tests.md](../../docs/specs/m3-tests.md) §1. Gate:
precision **100%** (zero false positives) and recall **100%** on the extended
corpus; the frozen M1 corpus re-runs unchanged.

- Runner: `eval/m3_resolution/run.py` (hermetic: corpus copied to tmp dirs,
  stores under tmp; no network). Mirrors `eval/m1_resolution/run.py` accounting
  exactly, with both gates tightened to 1.0 and `MIN_RESOLVABLE = 12`.
- Corpus: 25 hand-written Python files / **16 refs** — **12 resolvable**,
  **4 must-stay-unresolved**. Ground truth hand-listed per ref in `manifest.json`
  (key = file + target_name + in_symbol; two-way coverage enforced by `run.py`).

## Case list (expected outcomes)

| # | ref | expected | pattern |
|---|---|---|---|
| 1 | `top_user.py:caller -> add` | `arith.py:add` | plain top-level control (M1 unchanged) |
| 2 | `top_user.py:caller2 -> add` | `arith.py:add` | plain top-level control |
| 3 | `src/deep/importer.py:caller -> fn` | `src/pkgsrc/mod.py:fn` | src-layout import; `src/` is an ancestor root |
| 4 | `src/deep/importer.py:caller -> leaf` | `src/pkgsrc/sub/leaf.py:leaf` | src-layout sub-package module |
| 5 | `src/deep/importer.py:caller2 -> helper` | `src/pkgsrc/mod.py:helper` | src-layout, second symbol |
| 6 | `src/deep/nested_importer.py:caller -> g` | `src/a/b/c.py:g` | nested package `a.b.c` |
| 7 | `src/reexport_user.py:caller -> fn` | `src/pkgsrc/mod.py:fn` | one-hop `__init__` re-export |
| 8 | `src/alias_user.py:caller -> f` | `src/pkgsrc/mod.py:fn` | aliased src-layout import |
| 9 | `src/alias_user.py:caller2 -> f` | `src/pkgsrc/mod.py:fn` | aliased src-layout, 2nd call |
| 10 | `src/pkgsrc/__init__.py:wrapper -> fn` | `src/pkgsrc/mod.py:fn` | single-dot relative, own package dir |
| 11 | `src/pkgsrc/sub/__init__.py:wrap -> leaf` | `src/pkgsrc/sub/leaf.py:leaf` | single-dot in nested `__init__` |
| 12 | `src/shadow_local_user.py:caller -> fn` | `src/shadow_local_user.py:fn` | local def wins over sibling-scope import |
| 13 | `src/shadow_ambig_user.py:caller -> fn` | **unresolved** | module-level import + def (M1 ambiguity) |
| 14 | `src/amb_user.py:caller -> fn` | **unresolved** | ambiguous multi-root (zero-FP, I2) |
| 15 | `src/deepchain_user.py:caller -> fn` | **unresolved** | re-export chain deeper than one hop |
| 16 | `src/multi/sub/x.py:caller -> fn` | **unresolved** | multi-dot relative never maps |

## RED run (verbatim, pre-implementation)

Command: `uv run python eval/m3_resolution/run.py` (exit code **1**)

```
== python ==
  files=25 refs=16 resolvable=12 resolved=6 correct=5
  precision = 0.8333 (gate: 1.0000)
  recall    = 0.4167 (gate: 1.0000)
  FALSE POSITIVE: ('src/amb_user.py', 'fn', 'caller') -> {'file': 'amb/mod.py', 'name_path': 'fn'} (must stay unresolved)
  MISS: src-layout (3), nested package (1), single-dot (2), one-hop re-export (1)
  gate: FAIL
RESOLUTION GATE: FAIL
```

Five resolvable cases already pass (flat top-level ×2, local-shadow, plus the
3 guard unresolved cases), confirming M1 behavior is preserved. Seven
resolvable cases are missed and one must-stay-unresolved case is a false
positive — exactly the M3.1 behavioral gap. M1 runner re-run: `gate_pass=true`
(unchanged).

## Ground-truth derivation notes

- **Source-root cases (3–6, 8–9):** importer is at `src/deep/` or `src/`, so
  `src/` is an ancestor root but neither the repo root nor (for `src/deep/`)
  the importer's own dir. The old candidate list (repo-root + own-dir only)
  cannot see it; the new ancestor-root rule maps uniquely (oracle-verified).
- **Single-dot (10–11):** `.mod` maps only inside the importing file's own
  package dir; exactly one file exists there.
- **One-hop re-export (7):** `from pkgsrc import fn` maps to
  `src/pkgsrc/__init__.py`, which does `from .mod import fn`; following that
  single dot one hop lands on `src/pkgsrc/mod.py:fn` (the original definition).
- **Deeper chain (15):** `__init__ -> mod -> base` needs two hops; unresolved.
- **Ambiguous (14):** `amb/mod.py` exists at both the repo root and `src/`;
  two candidates ⇒ zero-FP refusal (I2), never first-present-wins.

### Ambiguities flagged (simplest resolution chosen)

1. **Re-export target symbol.** The spec says the external importer case is
   "resolved" but does not name the target. Chosen: the ORIGINAL definition
   (`pkg/mod.py:fn`), reached by following the single-dot re-export one hop —
   not a synthetic `__init__` symbol. Deeper chains stay unresolved.
2. **Local shadow fixture.** A module-level `from pkg.mod import fn` plus a
   module-level `def fn` is UNRESOLVED under the frozen M1 rules (def+import
   ambiguity), which contradicts the literal "same scope ⇒ local wins" row.
   Chosen fixture: the import lives in a sibling function (not visible to the
   caller), so rule 1 returns the local def — faithful to "local wins" while
   keeping M1 rules unchanged.
