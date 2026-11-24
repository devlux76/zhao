# M2.3 dogfood results

- clone: `/tmp/glyphon-dogfood-9h0_ibec/clone`
- source repo: `/home/mirai/.local/share/opencode/worktree/236992/m0`
- calls logged: 66

## Gates (m2.md §5, m2-tests.md §6)

| gate | verdict | detail |
|---|---|---|
| apply failure <1% | PASS | 0/6 attempts failed (0.00%) |
| 0 fidelity violations | PASS | 0 violation(s) |
| 0 silent wrong-targets | PASS | 0 violation(s) |
| navigation on gated tasks | PASS | missing on: none |

**Task completion: 7/7** (M2 exit expects ≥10 completed tasks).

**Overall: PASS**

## Per-task

| task | category | target | nav req | nav tools used | read tools | applies | completed | wrong-target |
|---|---|---|---|---|---|---|---|---|
| m3-01 | insert-after | `src/glyphon/graph.py:ref_id` | no | — | diagnostics, inspect | 1 | yes | no |
| m3-02 | delete-unreferenced-definition | `src/glyphon/mcp_server.py:inspect` | no | uses | diagnostics, inspect, uses | 1 | yes | no |
| m3-03 | text-edit | `src/glyphon/indexer.py:_has_pack_suffix` | yes | search, where | diagnostics, inspect, search, where | 1 | yes | no |
| m3-04 | apply-batch | `src/glyphon/graph.py:symbol_id` | no | — | diagnostics, inspect | 1 | yes | no |
| m3-05 | cross-file-rename | `src/glyphon/packs/__init__.py:supported_extensions` | yes | uses, where | diagnostics, inspect, uses, where | 1 | yes | no |
| m3-06 | strict-refusal-preview-only | `src/glyphon/state.py:default_state_dir` | no | — | — | 0 | yes | no |
| m3-07 | insert-before | `src/glyphon/packs/__init__.py:pack_for_path` | no | — | diagnostics, inspect | 1 | yes | no |

### Check details

- **m3-01**: file_contains: ok; file_contains: ok; body_contains: ok; parses: ok
- **m3-02**: def_absent: ok; file_not_contains: ok; parses: ok
- **m3-03**: body_contains: ok; body_contains: ok; body_not_contains: ok; parses: ok
- **m3-04**: body_contains: ok; body_not_contains: ok; parses: ok
- **m3-05**: file_contains: ok; file_not_contains: ok; file_contains: ok; file_not_contains: ok; parses: ok; parses: ok
- **m3-06**: bytes_unchanged: ok; file_contains: ok; file_contains: ok
- **m3-07**: file_contains: ok; file_contains: ok; body_contains: ok; parses: ok

## Call counts

- activate_repo: 33
- apply_batch: 2
- delete: 2
- diagnostics: 7
- insert_adjacent: 5
- inspect: 6
- rename: 3
- search: 1
- status: 1
- text_edit: 2
- uses: 2
- where: 2
