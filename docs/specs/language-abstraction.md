# Language-Pack Abstraction Refactor (bug 3f80bdc)

Status: draft · Owner: orchestrator · Post-M3, BEFORE TIOBE wave-1
([language-packs.md](../language-packs.md), coverage card glyphon:b393039).
Independent review finding 4 (issue #4): language-specific behavior leaks
into the core engine via `lang` branches; move it behind the pack contract.
Incremental refactor, NOT a rewrite. The shared resolution rule engine stays.

## 1. Current branching surface (verified)

`src/glyphon/resolve.py` branches on `lang` for:
- module→file candidates: `_module_candidates` (Python ancestor source-roots
  + exactly-one) vs `_ts_module_candidates` (TS relative/bare); selected at
  the mapper (`_module_to_file` / `_ts_module_to_file`).
- the import/re-export target hop: `_reexport_ids` (Python one-hop) vs
  `resolve_ts.ts_target_ids` (TS named/default/re-export).
- binding/import analysis dispatch (`if lang == "python"`), though the
  analysis itself already lives in the packs (`analyze_bindings`,
  `analyze_imports`, `analyze_exports`).
- unsupported-language guards (`lang not in (...)` ⇒ None).

The packs already own extraction + binding/import/export analysis. The
refactor moves the REMAINING resolution behavior (module mapping + target
hop) behind pack capabilities so the core never branches on `lang`.

## 2. Target contract

Extend `LanguagePack` (packs/__init__.py) with resolution capabilities:

```python
class LanguagePack(Protocol):
    language_id: str
    extensions: tuple[str, ...]
    def parse(self, source: bytes) -> Tree: ...
    def extract(self, tree, source) -> Extraction: ...
    # NEW resolution capabilities:
    def analyze(self, tree: Tree) -> Analysis: ...
        # uniform binding/import/export analysis (wraps the pack's existing
        # analyze_bindings/analyze_imports[/analyze_exports]); Analysis is a
        # shared dataclass the core rule engine consumes.
    def module_candidates(self, file: str, module: str) -> list[str]: ...
        # pack-specific candidate list (Python ancestor roots; TS relative/
        # bare). Core applies the shared exactly-one-present rule.
    def target_ids(self, file, name, plain_ids, analysis_for, hop_mapper) -> list[int]: ...
        # pack-specific import/re-export hop (Python _reexport_ids; TS
        # ts_target_ids). Core supplies plain_ids + the hop_mapper.
```

- Core (`_resolve_core`, `resolve_ref`, `MapResolver`) calls
  `pack.analyze / pack.module_candidates / pack.target_ids`; the shared
  local-rule engine (0a/0b/0c/1) and the exactly-one-candidate rule stay
  language-neutral in the core.
- The mapper's presence probe + exactly-one selection remain core (shared
  zero-FP guarantee); only candidate GENERATION is pack-specific.
- Unsupported language: `pack_for_path` ⇒ None ⇒ resolution None (explicit,
  unchanged). No `lang` string branches remain in resolve.py.
- `resolve_ts.py` folds into the TS pack (or stays as its impl module);
  `resolve.py` keeps only shared engine + Python-agnostic orchestration.

## 3. Conformance + third-language validation

- **Pack conformance suite** (tests/m3/test_pack_conformance.py or eval/):
  for EACH pack, run a common scenario set (local shadow, import binding,
  re-export hop, ambiguous multi-candidate refusal, unsupported) and assert
  the shared invariants (zero-FP, resolved⇔USES, bulk==incremental). The
  existing shape gate + resolution manifests remain the per-language gates.
- **Third language (Go, minimal — TIOBE wave-1 start):** a real Go pack
  implementing the contract (func/method extraction, call refs, package
  import mapping conservative: import-path suffix → repo file, exactly-one;
  no GOPATH/module guessing). A small Go resolution manifest proves the
  interface generalizes BEFORE it is declared stable. Go is wave-1's first
  new language; this validates the abstraction with real use, not a toy.

## 4. Invariants / acceptance

- Behavior identical for Python + TS: 381+ suite green, M1/M3 resolution
  manifests 100%/100%, rename gate, shape identity — all unchanged.
- No `lang ==`/`lang not in` branches in resolve.py (grep-clean).
- Pack conformance suite green for Python, TS, Go.
- Go manifest: precision 100% (zero-FP), recall reported (characterize).
- Every src file ≤500 lines (the resolve.py split precedes this — headroom).
- Independent review of the abstraction (GLM-5.3) before wave-1 expands.

## 5. Sequencing

1. resolve.py split (behavior-preserving headroom) — precedes this.
2. Contract extension + migrate Python/TS behavior behind it (no behavior
   change; conformance suite proves equivalence).
3. Go pack + manifest (validates the interface).
4. Review; then TIOBE wave-1 continues (Java/C/C++/C#/JS) on the stable
   contract.