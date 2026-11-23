# M1.1 Test Spec — Python Read Core

Status: draft · Owner: orchestrator · Tests implement [m1.md](m1.md).
Protocol: **red first** (modules absent ⇒ ImportError), then green. Hermetic:
fixture repos and stores under tmp_path only; no network; deterministic.
Test files live under `tests/m1/` (the M0 suite in `tests/` stays untouched
and must keep passing: 27 tests).

## 1. Canonical fixture repo (conftest builds under tmp_path)

`proj/` — all original code:

```
proj/pkg/__init__.py      (empty file)
proj/pkg/core.py:
    def helper(x):
        return x + 1

    class Calc:
        def double(self, x):
            return helper(x) * 2

proj/app.py:
    from pkg.core import helper

    def main():
        return helper(1)

    def shadow(param_helper):
        helper = param_helper
        return helper(2)

    def uses_attr(obj):
        return obj.method()

proj/dupe.py:
    def twin():
        return 1

    def twin():
        return 2

    def caller():
        return twin()
```

Fixture variants built by individual tests (modified copies under tmp_path):
CRLF file, tab-indented file, decorated defs, syntax-error file, deleted
file, modified file.

## 2. state — tests/m1/test_state.py

| Case | Given | When | Then |
|---|---|---|---|
| default dir | — | default_state_dir() | Path under platformdirs user state dir, name "glyphon" |
| deterministic store | repo path | repo_store_dir twice | identical; under <state>/repos/; 16-hex-char leaf |
| distinct repos | two repo paths | repo_store_dir each | different leaves |

## 3. Python pack — tests/m1/test_pack_python.py

| Case | Given | When | Then |
|---|---|---|---|
| symbols core.py | fixture | extract | helper (function), Calc (class), Calc/double (method); name_paths exact |
| ranges | core.py | extract | helper range covers whole def; body range = `return x + 1` block; Calc/double body excludes signature |
| decorated | `@dec\ndef f():\n    pass\n` | extract | range includes decorator; body = pass block |
| refs call | app.py | extract | main's helper(1) → kind call, target helper, in_symbol main |
| refs attribute | app.py | extract | obj.method() → attribute_call, target "obj.method", in_symbol uses_attr |
| module-level call | `helper(3)\n` appended | extract | ref in_symbol None |
| imports | app.py | extract | ExtractedImport(module="pkg.core", names=["helper"]) |
| plain import | `import pkg.core as pc\n` | extract | module pkg.core, names [], alias pc |
| relative import | `from . import x\n` | extract | module ".x" or as-written with dots preserved (spec §3.2); unresolved later |
| tolerant | b"def broken(:" | parse+extract | no raise; symbols may be partial; no exception |
| registry | — | get_pack("python"), pack_for_path("a.py") | Python pack; pack_for_path("a.rs") None; get_pack("nope") KeyError |

## 4. graph — tests/m1/test_graph.py

| Case | Given | When | Then |
|---|---|---|---|
| schema idempotent | tmp store | open_graph + init_schema twice | no error |
| replace_file | core.py extraction | replace_file | File node + 3 symbols + DEFINES edges queryable |
| deterministic ids | same extraction twice (fresh stores) | replace_file | identical symbol ids |
| reindex replace | replace_file, then changed extraction | replace_file | old symbols gone, new present, no orphans |
| remove_file | indexed file | remove_file | file, symbols, refs, edges gone |
| resolved edge | app.py + core.py indexed, resolution run | query USES | main's helper ref USES core.helper; resolved=true |
| unresolved kept | dupe.py caller→twin | resolve | resolved=false, ref retained |

## 5. Resolution — tests/m1/test_resolve.py

| Case | Given | Then |
|---|---|---|
| same-file unique | core.py Calc/double calls helper | resolved → helper (core.py) |
| from-import cross-file | app.py main calls helper | resolved → pkg/core.py helper |
| ambiguous same-file | dupe.py caller calls twin (2 defs) | unresolved |
| local assignment shadow | app.py shadow calls helper after `helper = param_helper` | unresolved |
| parameter shadow | `def f(helper):\n    return helper(1)\n` | unresolved |
| attribute call | uses_attr obj.method() | unresolved |
| unknown name | call to `nonexistent()` | unresolved |
| module rebinding | `def g():\n    pass\ng = 1\ng()\n` | g() unresolved |
| zero false positives | whole fixture corpus | every resolved ref matches fixture ground truth exactly |
| recall | fixture corpus | ≥90% of statically-resolvable refs resolved (ground truth list in conftest) |

## 6. indexer — tests/m1/test_indexer.py

| Case | Given | When | Then |
|---|---|---|---|
| cold index | fixture proj | index_repo | report: 4 files indexed (incl. empty __init__), symbols/refs counts match extraction; skipped 0 |
| incremental skip | indexed proj | index_repo again | skipped == files, indexed 0 |
| change detection | modify app.py bytes | index_repo | app.py reindexed; others skipped |
| deletion | delete dupe.py | index_repo | removed 1; dupe symbols gone |
| walk excludes | add __pycache__/x.py, .venv/y.py | walk_repo | excluded |
| walk non-git | proj without .git | walk_repo | same supported files found |
| stale detection | modify file after index | stale_files | [that file] |
| freshness I6 | indexed proj | for every symbol: reparse live file, locate definition by name_path | stored ranges == live ranges (round-trip) |
| single txn per file | syntax-error file added | index_repo | file stored with parse diagnostics; other files unaffected; no partial symbol sets |

## 7. read API — tests/m1/test_read.py

| Case | Given | When | Then |
|---|---|---|---|
| activate | fixture proj | activate_repo | Repo; schema present; no auto-index (status files 0) |
| status | indexed | status | counts + stale [] |
| outline | indexed | outline("pkg/core.py") | helper, Calc, Calc/double sorted by start |
| inspect | indexed | inspect_symbol("Calc/double") | record + sig_hash; body bytes retrievable |
| inspect ambiguous | two files define same name_path, file=None | inspect_symbol | ValueError listing candidates (no silent pick) |
| where | indexed | where("helper") | core.py helper (last-segment match) |
| uses | indexed | uses("helper") | main's call site (+ Calc/double's) with file/in_symbol/ranges |
| impact layers | chain fixture a→b→c via calls | impact("c", 3) | layered users-of-users, dedup, sorted |
| impact depth | same | impact("c", 1) | direct users only |
| search FTS | indexed | search("help") | helper ranked first (FTS over name_path) |
| diagnostics | syntax-error file | diagnostics | parse_errors non-empty; unresolved refs listed |
| diagnostics clean | core.py | diagnostics | parse_errors [] |

## 8. Hygiene

- `uv run pytest` runs BOTH suites: M0 (27) + M1.1; all green at the end.
- No writes outside tmp_path; Ladybug embedded; no Qdrant needed for M1.1.
- Hypothesis (I6 round-trip) derandomized, database=None.
- Red evidence: collection errors for absent m1 modules before implementation.
