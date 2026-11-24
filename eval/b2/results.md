# B2 — static token-win measurement

Static and deterministic: no agent run, no network, no tokenizer dependency. The corpus is 10 real functions in this checkout. For each, two instructions describe the same byte change:

- **structural**: `replace_body` with `path`, `name_path` and the full replacement body (`apply:false`).
- **line/diff**: `apply_batch` with `path`, an exact `start-end` line range and one unified-diff hunk (3 context lines).

The structural body is spliced with the independent dogfood oracle (same byte rules as production writes). The hunk is replayed by a single-hunk applier that trusts only the header's old line count. Both results are compared byte-for-byte and must match; no task is recorded otherwise. Sizes count the compact JSON instruction text: characters, UTF-8 bytes and the chars/4 token estimate. The addressing-only comparison drops the body/hunk payloads. This is a measurement, not a gate: the script exits 0 on equivalence, whatever the ratios say.

## Per-task results

| task | target | lines | struct chars | diff chars | char ratio | struct tok | diff tok | addr ratio | equal bytes |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| b2-01 | `src/glyphon/indexer.py:_has_pack_suffix` | 56-60 | 468 | 449 | 0.959 (95.9%) | 117 | 113 | 0.814 (81.4%) | yes |
| b2-02 | `src/glyphon/graph.py:symbol_id` | 167-169 | 380 | 492 | 1.295 (129.5%) | 95 | 123 | 0.909 (90.9%) | yes |
| b2-03 | `src/glyphon/graph.py:ref_id` | 173-174 | 286 | 423 | 1.479 (147.9%) | 72 | 106 | 0.946 (94.6%) | yes |
| b2-04 | `src/glyphon/graph.py:enclosing_for` | 150-163 | 728 | 440 | 0.604 (60.4%) | 182 | 110 | 0.864 (86.4%) | yes |
| b2-05 | `src/glyphon/state.py:default_state_dir` | 14-17 | 333 | 377 | 1.132 (113.2%) | 84 | 95 | 0.800 (80.0%) | yes |
| b2-06 | `src/glyphon/state.py:repo_store_dir` | 21-28 | 593 | 476 | 0.803 (80.3%) | 149 | 119 | 0.829 (82.9%) | yes |
| b2-07 | `src/glyphon/packs/__init__.py:canonical_target` | 53-63 | 828 | 395 | 0.477 (47.7%) | 207 | 99 | 0.828 (82.8%) | yes |
| b2-08 | `src/glyphon/packs/__init__.py:remember_source` | 107-113 | 487 | 486 | 0.998 (99.8%) | 122 | 122 | 0.859 (85.9%) | yes |
| b2-09 | `src/glyphon/packs/__init__.py:cached_source` | 117-121 | 372 | 376 | 1.011 (101.1%) | 93 | 94 | 0.878 (87.8%) | yes |
| b2-10 | `src/glyphon/packs/__init__.py:pack_for_path` | 133-138 | 396 | 427 | 1.078 (107.8%) | 99 | 107 | 0.878 (87.8%) | yes |

## Aggregate

- Structural instruction: **4871 chars**, 4875 bytes, 1220 estimated tokens.
- Line/diff instruction: **4341 chars**, 4345 bytes, 1088 estimated tokens.
- Char ratio (line/diff ÷ structural): **0.891 (89.1%)** — line/diff path is shorter.
- Token-estimate ratio: **0.892 (89.2%)**.
- Addressing-only ratio: **0.859 (85.9%)** (730 vs 850 chars).
- Equivalence: 10/10 tasks produced identical bytes; no approximations.

## Interpretation

A ratio below 1.0 means the line/diff instruction is cheaper to transmit; above 1.0 favours the structural form. The full-instruction ratio includes the edit payload itself (body vs hunk), while the addressing-only ratio isolates how expensively the target is named. Both are reported because a win in one does not imply a win in the other. No threshold is applied.
