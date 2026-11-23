# M3 Test Spec — Cross-file + Full Write Engine

Status: draft · Owner: orchestrator · Tests implement [m3.md](m3.md).
Red-first; hermetic (tmp repos/stores); existing suites (243) stay green.
Files under `tests/m3/`. Reuse m1/m2 fixture builders where practical.

## 1. Resolution recall — tests/m3/test_resolution_recall.py (M3.1)

| Case | Given | Then |
|---|---|---|
| src-layout package import | proj/src/pkg/mod.py defines fn; proj/src/app.py `from pkg.mod import fn` + call | cold+warm index: call RESOLVED; uses(fn) includes app.py |
| nested package | src/a/b/c.py, importer `from a.b.c import g` | resolved both paths |
| __init__ re-export one hop | pkg/__init__.py `from .mod import fn`-style bound re-export; importer `from pkg import fn` | resolved (one hop; deeper chains unresolved) |
| ambiguous multi-root | pkg/mod.py exists under TWO ancestor roots | UNRESOLVED (zero-FP refusal, I2) |
| local shadow wins | import fn + local `def fn` in same scope | call resolves to LOCAL (M1 rules unchanged) |
| top-level unchanged | M1 fixture (from arith import add) | resolved exactly as before |
| freshness: late package file | index, THEN add src/pkg/new.py + importer, reindex | uses() finds new caller without re-activation (c1dcd41) |
| freshness: removed file | resolve, remove target file, reindex | refs into it reset unresolved; no dangling USES |
| walk snapshot | concurrent-ish mutation during walk (simulated) | no torn stats / crash (c1dcd41) |
| extended manifest | eval/m3_resolution corpus (new; M1 corpus frozen) | precision 100% / recall 100%; M1 manifest re-run identical |

## 2. Single-file toolset — tests/m3/test_write_ops.py (M3.2)

| Case | When | Then |
|---|---|---|
| insert_adjacent before/after | new def adjacent to target | preview ok, no mutation; apply: symbol present at same scope, order correct, validation clean, journal+reindex |
| insert collision | existing name_path at scope | `collision` refusal, no mutation |
| delete no callers | isolated def | removed; validate; journal; undo restores |
| delete with callers | resolved uses exist | `has_callers` refusal + caller list; no mutation |
| text_edit unique | find occurs once | replaced; validate; journal |
| text_edit absent/duplicate | 0 / >1 occurrences | `unknown_target` / `ambiguous_match` + offsets; no mutation |
| batch clean | 2–3 compatible ops, one file | preview cumulative; apply: ONE journal entry, ONE write, ONE reindex; undo restores pre-batch |
| batch any-op refusal | one op bad | whole batch refused, ZERO mutation, no journal |
| batch conflict | overlapping ops | `batch_conflict` refusal |
| revision gate all tools | stale pin | `stale_revision` + candidates; no mutation |
| preview-is-a-promise | each new tool | apply diff/bytes/validation == preview |

## 3. Rename — tests/m3/test_rename.py (M3.3)

| Case | Given | Then |
|---|---|---|
| clean cross-file rename | def + resolved callers in 2 files | preview lists all sites; apply: def+callers updated, ONE batch_id, all files reindexed, uses(new_name) complete, uses(old)==[] |
| 0 missed callers | rename corpus (eval/rename/) | every resolved caller updated; gate counts |
| collision | new_name exists at affected scope | `collision` refusal, no mutation |
| strict uncertainty | getattr/dynamic/re-export/shadow site | `scope_uncertain` refusal + list; no mutation |
| non-strict | same, strict=false | applies with warnings listed |
| rollback | simulate mid-batch write failure | already-written files restored; graph consistent |
| undo batch | applied rename | undo{batch_id} restores ALL files atomically |
| package-import callers | src-layout callers (M3.1) | rename updates them too (recall dependency) |

## 4. Transport parity + surface extension — tests/m3/test_http_parity.py (M3.4)

| Case | Then |
|---|---|
| HTTP initialize/tools/list | same tool set + descriptions as stdio (17 tools: the 12 + insert_adjacent, delete, text_edit, apply_batch, rename) |
| parity | identical tools/call requests → byte-identical JSON payloads over stdio vs HTTP (read + write + refusal cases, INCLUDING the new tools) |
| HTTP error taxonomy | isError + envelopes identical |
| one active repo | HTTP activate/re-activation handle discipline same as stdio |
| surface: insert_adjacent | MCP preview default no-mutation; apply adds symbol; collision envelope |
| surface: delete | has_callers envelope with caller list; no-callers apply removes |
| surface: text_edit | unique apply; ambiguous_match envelope with occurrences |
| surface: apply_batch | cumulative apply ONE journal entry; any-op refusal envelope, zero mutation |
| surface: rename | preview sites/uncertainty; strict scope_uncertain envelope; apply updates callers; undo {batch_id, apply:true} restores ALL files |
| recover at activate | crash-state fixture (journal row, disk at pre-image) ⇒ activate_repo reconciles (row cleared) per §3.6 |

Entry: `python -m glyphon.mcp_server --http [--host H --port P]` (env
GLYPHON_HTTP_HOST/PORT, default 127.0.0.1:8765); console script glyphon-mcp
stays stdio. Tests drive HTTP via the mcp SDK streamable-HTTP client
(probe the installed 2.x API), free port per test, subprocess always reaped.

## 5. Hardening — tests/m3/test_hardening.py (M3.5)

| Case | Then |
|---|---|
| lock-wait | second activate while locked: waits, succeeds within bound; over bound ⇒ `store_locked` structured refusal |
| journal per-repo | two repos, same state dir, same rel-path: undo isolated per repo |
| journal connection | one reused connection per active repo; closed on deactivation |
| blank lines | replacement body with empty lines: NO trailing whitespace; oracle replay matches; B4 green |
| TS default-export | named import of default export: NOT falsely resolved (ae74488) |
| TS recall | filed fb814aa cases resolve |

## 6. B2 token win — eval/b2/ (measurement, not a unit suite)

Same task corpus driven two ways (structural name_path addressing vs
line/diff-based addressing); tokens in/out measured per task; results +
methodology → eval/b2/results.md. Win reported, not gated on an absolute
number (perf policy: characterize).

## 7. Hygiene

Full suite green incl. 243 prior; no network; tmp only; deterministic;
red evidence recorded per slice before implementation. Dogfood re-run with
extended tasks after M3.2–3.4 (gates unchanged, m2-tests §6).
