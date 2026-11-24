# M2.3 dogfood results

> Note (M3 exit): this frozen log predates the 0104751 splice/oracle
> blank-line convention. Re-scoring it with the current (stricter) oracle
> reports fidelity deltas that are exactly the pre-fix trailing-whitespace
> bytes — the historical PASS stands for the engine version that produced it.

- clone: `/tmp/glyphon-dogfood-osgqgmrv/clone`
- source repo: `/home/mirai/.local/share/opencode/worktree/236992/m0`
- calls logged: 53

## Gates (m2.md §5, m2-tests.md §6)

| gate | verdict | detail |
|---|---|---|
| apply failure <1% | PASS | 0/12 attempts failed (0.00%) |
| 0 fidelity violations | PASS | 0 violation(s) |
| 0 silent wrong-targets | PASS | 0 violation(s) |
| navigation on gated tasks | PASS | missing on: none |

**Task completion: 12/12** (M2 exit expects ≥10 completed tasks).

**Overall: PASS**

## Per-task

| task | category | target | nav req | nav tools used | read tools | applies | completed | wrong-target |
|---|---|---|---|---|---|---|---|---|
| df-01 | docstring | `src/glyphon/graph.py:ref_id` | no | — | inspect | 1 | yes | no |
| df-02 | return-expression | `src/glyphon/graph.py:symbol_id` | no | — | inspect | 1 | yes | no |
| df-03 | loop-to-comprehension | `src/glyphon/indexer.py:stale_files` | yes | search, uses | inspect, search, uses | 1 | yes | no |
| df-04 | loop-to-comprehension | `src/glyphon/packs/__init__.py:pack_for_path` | no | — | inspect | 1 | yes | no |
| df-05 | guard-clause | `src/glyphon/indexer.py:_has_pack_suffix` | yes | search | inspect, search | 1 | yes | no |
| df-06 | logic-bug-fix | `src/glyphon/packs/__init__.py:remember_source` | yes | search, where | inspect, search, where | 1 | yes | no |
| df-07 | rename-local | `src/glyphon/state.py:default_state_dir` | no | — | inspect | 1 | yes | no |
| df-08 | simplify-conditional | `src/glyphon/resolve.py:_ts_module_candidates` | yes | search | inspect, search | 1 | yes | no |
| df-09 | extend-error-message | `src/glyphon/graph.py:set_resolved` | no | — | inspect | 1 | yes | no |
| df-10 | docstring | `src/glyphon/resolve.py:MapResolver/resolve` | yes | search | inspect, search | 1 | yes | no |
| df-11 | rename-local | `src/glyphon/graph.py:_rows` | yes | search | inspect, search | 1 | yes | no |
| df-12 | guard-clause | `src/glyphon/read.py:impact` | no | — | diagnostics, inspect | 1 | yes | no |

### Check details

- **df-01**: body_has_docstring: ok; body_contains: ok; parses: ok
- **df-02**: body_contains: ok; body_contains: ok; parses: ok
- **df-03**: body_not_contains: ok; body_contains: ok; body_contains: ok; parses: ok
- **df-04**: body_contains: ok; body_not_contains: ok; parses: ok
- **df-05**: body_contains: ok; body_contains: ok; parses: ok
- **df-06**: body_contains: ok; body_not_contains: ok; parses: ok
- **df-07**: body_contains: ok; body_contains: ok; body_not_contains: ok; byte_equal_outside_body: ok; parses: ok
- **df-08**: body_contains: ok; body_not_contains: ok; parses: ok
- **df-09**: body_contains: ok; body_contains: ok; parses: ok
- **df-10**: body_has_docstring: ok; body_contains: ok; parses: ok
- **df-11**: body_contains: ok; body_contains: ok; body_not_contains: ok; parses: ok
- **df-12**: body_contains: ok; byte_equal_outside_body: ok; parses: ok

## Call counts

- diagnostics: 6
- inspect: 12
- replace_body: 25
- search: 6
- status: 1
- uses: 2
- where: 1
