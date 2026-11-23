# M1 Resolution Recall Gate — Results

Spec: [../../docs/specs/m1.3.md](../../docs/specs/m1.3.md) §3 · Gate
([../docs/evaluation.md](../../docs/evaluation.md) M1 row): precision **100%**
(zero false positives), recall **≥95% Python / ≥90% TS** on fixtures, remainder
flagged unresolved.

- Date: 2026-11-23
- Runner: `eval/m1_resolution/run.py` (hermetic: corpus copied to tmp dirs,
  stores under tmp; no network)
- Versions: Python 3.14.5, ladybug 0.22.3, tree-sitter 0.27.0,
  tree-sitter-python 0.25.0, tree-sitter-typescript 0.23.2
- Machine: Intel Core i9-8950HK @ 2.90GHz, 12 cores, 29 GB RAM, Linux x86_64

## Corpus

Hand-written original fixtures (no third-party code), larger than the unit
fixtures: **14 Python files / 58 refs** and **11 TS files / 33 refs**. Ground
truth hand-listed per ref in `manifest.json` (key = file + target_name +
in_symbol; unique by construction; `run.py` enforces two-way coverage).

Resolvable patterns covered:

- Python (**43 resolvable refs**, gate minimum 40): same-file (incl. call
  chains, diamonds, cycles), cross-file from-import, package `__init__`,
  subpackage module, aliased imports (bound name → original symbol),
  method-in-own-class, method→module function, nested-scope calls,
  class-constructor call.
- TS (**22 resolvable refs**, gate minimum 20): relative imports (`./x`,
  `../x`), directory→index files, explicit `./index` imports, same-file,
  arrow bodies (exported + non-exported) resolving through relative imports,
  aliased imports, method→module function, nested-scope calls.

Must-stay-unresolved cases (26 total: 15 Python, 11 TS): duplicate module
defs, module rebinding (def + assignment), param/assignment shadows,
attribute calls, builtins with no static candidate, module-level and
function-local star imports, relative imports (Python, unresolved in M1),
re-export through `__init__` (imported name is not a symbol), alias original
name, bare specifiers (node_modules never guessed), `new` without a
candidate, default import of a module with no `default` symbol, and the
conservative scope cases below.

### Conservative-rule ground-truth notes (hand-derived from m1.md §3.5)

These are statically *plausible* calls the spec's conservative rules keep
unresolved; they are listed as `expected: null`, not counted against recall:

1. **Parent → own nested def** (`core.py outer→inner`, `nested.py top→mid_b`,
   `nested.ts outer→midB`): rule 0a — the enclosing function scope binds the
   nested def's name; rule 1 would also be scope-ineligible.
2. **Sibling nested defs** (`nested.py top/mid_b→mid_a`,
   `nested.ts outer/midB→midA`): rule 0a — the *parent* function scope binds
   the sibling's name ("nested def/class named t" is a rule-0 binding).
3. **Calls to const-bound TS arrows** (`app.ts viaArrow→run`,
   `arrows.ts callsLocal→local`): `const` declarators are module-level
   *other* bindings (m1.2.md §3 rule-0 list; m1.md §3.5 rule 0c — only a
   single def/class binding proceeds). Arrows resolve refs they CONTAIN
   (counted above); calls TO them stay unresolved.

## Run output (verbatim)

Command: `.venv/bin/python eval/m1_resolution/run.py` (exit code 0)

```
== python ==
  files=14 refs=58 resolvable=43 resolved=43 correct=43
  precision = 1.0000 (gate: 1.0000)
  recall    = 1.0000 (gate: >= 0.95)
  gate: PASS
== typescript ==
  files=11 refs=33 resolvable=22 resolved=22 correct=22
  precision = 1.0000 (gate: 1.0000)
  recall    = 1.0000 (gate: >= 0.90)
  gate: PASS
RESOLUTION GATE: PASS
```

| Language | refs | resolvable | resolved | correct | precision | recall | gate |
|---|---|---|---|---|---|---|---|
| Python | 58 | 43 | 43 | 43 | **100%** | **100%** (≥95%) | PASS |
| TypeScript | 33 | 22 | 22 | 22 | **100%** | **100%** (≥90%) | PASS |

Every hand-listed expectation matched the implementation exactly on the first
run — including all 26 must-stay-unresolved cases. Zero false positives, zero
recall misses; the 26 conservative-unresolved refs are stored with
`resolved=false` (uncertainty is data, not silence).

## Harness negative control

`run.py` was also run against a sabotaged copy of the manifest (in
/tmp, original untouched): one must-stay-unresolved ref claimed resolvable
(recall-miss detection) and one correct resolution given a wrong expected
target (false-positive detection). Output: Python recall 0.9773 with the MISS
listed; TS precision 0.9545 with the FALSE POSITIVE listed; overall
`RESOLUTION GATE: FAIL`, **exit code 1**. The gate fails nonzero as specified.