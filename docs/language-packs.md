# Zhao — Language Packs

Status: draft v2.0 · Standalone per-language plugins (`zhao-pack-<lang>`) built
from separate checkouts/repositories and discovered via
`importlib.metadata.entry_points(group="zhao.packs")`. The core Zhao engine
(`zhao`) ships free with zero bundled grammars; each language pack is packaged,
licensed, and marketed separately against the public `zhao.sdk` API.
Clean-rewrite specification (source of truth):
**[specs/pack-plugin-split.md](specs/pack-plugin-split.md)** (acceptance tests:
[specs/pack-plugin-split-tests.md](specs/pack-plugin-split-tests.md)).

## 1. Pack contract (`zhao.sdk`, `PACK_API_VERSION = 1`)

Every pack subclasses `BaseLanguagePack` (zero `getattr` probes in core; core
owns all source/tree/analysis caching):

```python
class BaseLanguagePack(ABC):
    api_version: int = 1
    language_id: str
    display_name: str
    pack_version: str = "0.1.0"
    extract_version: str = "1"
    resolution_version: str = "1"
    extensions: tuple[str, ...]
    uses_indexed_modules: bool = False
    default_indent: str = "    "

    def parse(self, path: str, source: bytes) -> Tree: ...
    def extract(self, tree: Tree, source: bytes) -> Extraction: ...
    def analyze(self, tree: Tree) -> Analysis: ...
    def module_candidates(self, file: str, module: str) -> Sequence[str]: ...
    def map_module(self, file: str, module: str, exists: Callable[[str], bool]) -> str | None: ...
    def target_ids(self, file: str, name: str, plain_ids, analysis_for, hop_mapper) -> Sequence[int]: ...
    def definition_name_range(self, tree: Tree, byte: int) -> tuple[int, int] | None: ...
    def reference_name_node(self, node: Node) -> Node | None: ...
    def check_spec(self) -> CheckSpec | None: ...
    # + defaulted addressing/rename hooks (matches_bare_name, sibling_scope,
    #   is_valid_identifier, rename_identifier, renamed_name_path,
    #   is_renameable_symbol, is_reexport_import, is_non_code_span,
    #   extra_rename_uncertainty — see specs/pack-plugin-split.md)
```

tree-sitter is the source of truth for structure and addressing. The core rule
engine resolves references; everything uncertain is reported, never guessed (I2).
Packs depend only on `zhao` (`zhao.sdk`), `tree-sitter`, and their grammar
wheel; core never imports any pack package.

### Container checks

`check_spec()` declares the `:latest` image, the command as an argv tuple,
and the file extensions the check accepts. A pack without a check returns
`None`. An optional `build` holds a Dockerfile for an image named
`zhao-check-<name>:latest`. An optional `parse_diagnostics(output)` adapter
maps bounded stdout and stderr to repository-relative paths and one-based
lines and columns.

The runner sets the working directory to the read-only snapshot at `/src`.
The command receives NUL-separated absolute snapshot paths on stdin and can
write temporary files under `/tmp`. File checks get only their selected files.
A spec with `whole_project=True` also gets regular files from the tracked
working tree, including configuration, with the proposed changes overlaid.
Checks run without network access and use the locally resolved image digest.

## 2. v1 packs

- **Python** — LEGB scope; import-graph resolution; decorators outside body
  range; docstrings inside body are content. The container check runs
  `py_compile` with bytecode output under `/tmp`.
- **TypeScript / JavaScript** — one pack, two grammars; block scope; module
  resolution; re-exports flagged. Bun parses and transpiles selected files
  individually, without resolving imports.
- **Go** — container syntax check with `gofmt -l -e`.
- **Elixir** — container syntax check with `Code.string_to_quoted`.

Scope model v1 is conservative: same-file lexical scope + import-graph
resolution. Anything uncertain is surfaced (`resolved: false`, or
`scope_uncertain` for rename), and strict rename (policy P2) degrades to
preview-only with an explicit uncertainty list rather than guessing.

## 3. Optional LSP resolution backend (M3+)

The weakest joint in a tree-sitter-only design is rename/scope accuracy in
dynamic languages. The fix is **not** LSP-first (that kills the zero-service
story). Instead, LSP is an **optional backend behind `scope_model()` /
`resolve_import()`**:

- No language server present ⇒ tree-sitter fallback (core invariant: zero
  required services).
- Server present ⇒ LSP-grade resolution and rename accuracy.

Accuracy becomes a spectrum, not a ceiling. The LSP client is an optional extra
that degrades gracefully; the core never imports it. This upgrades the earlier
"diagnostics enrichment" idea to a resolution/rename backend.

## 4. Rename rules and uncertainty

Per-pack `RenameRules` declare what may be renamed safely and how shadowing is
handled. Cross-file rename ([edit-engine.md](edit-engine.md)) uses resolved
`uses` sites; dynamic dispatch, `getattr`, re-exports, and monkeypatching are
flagged uncertain. Strict mode refuses apply while any affected file has
uncertain sites; non-strict applies with explicit warnings. String literals and
comments are not refs and are not auto-renamed (listed informationally).

### 4.1 Lean 4 (v2 plan)

**Priority:** after the v2 core, Python reference pack, and Elixir SDK-freeze
gate, before the other remaining packs
([rollout](specs/pack-plugin-split.md#5-rollout-sequence--sdk-freeze-gate)).
This is a plan, not an implemented pack. Build `zhao-pack-lean` as a separate
distribution using `zhao.sdk`, discovered through `zhao.packs`, with
`language_id = "lean"` and extension `.lean`; do not add a grammar or Lean
special cases to core.

**Parser feasibility is a release gate.** Evaluate a maintained Lean 4
tree-sitter grammar, including [tree-sitter-lean](https://github.com/Julian/tree-sitter-lean),
against pinned Lean toolchains and real projects before choosing and pinning a
grammar. Lean syntax is extensible by imports, notation and macros; this
grammar explicitly cannot model arbitrary extensions. Test both false errors
on valid code and false clean parses on invalid code, including custom syntax
and tactics. A clean static tree alone does not establish Lean validity.
Preserve I5 and byte-accurate boundaries: reject writes when coverage or
boundaries cannot be established, never silently accept an unvalidated edit.
If the tree-sitter SDK cannot express that safely, stop for a core contract
design review; an optional LSP or check cannot silently weaken parse-or-reject.
Record supported syntax and limitations rather than claiming full support
until the gate is met.

**Structure and resolution (to be verified against the chosen grammar):**

- Extract named `def`, `theorem`, `lemma`, `structure`, `inductive`, `class`
  and named `instance` declarations, including their original byte ranges and
  body ranges only where unambiguous. Track `namespace` nesting for qualified
  slash-delimited name-paths; `section` affects scope but is not assumed to be
  a namespace. Test reopened/nested namespaces, qualified names, private
  declarations, anonymous instances, and declarations without a replaceable
  body. Refuse ambiguous addresses or unsafe body edits rather than inventing
  names or ranges.
- Extract imports and syntactically identifiable references into the SDK's
  `Extraction`/`Analysis` for the existing graph. Resolve module names only
  against proven project source roots and a unique present candidate; do not
  guess dependencies or conflate modules with namespaces. Model local binders,
  shadowing, `open` and aliases conservatively. Notation, macros, generated
  declarations, type-class inference, and tactic references may hide uses:
  report unresolved/uncertain sites, and refuse strict rename when completeness
  cannot be proved. Do not equate graph callers with all proof dependencies.
- Lean's `lean --server` is a candidate for optional semantic enrichment,
  not a required service or a substitute for the parser safety gate. Its
  project/toolchain setup, lifecycle, diagnostics, and rename completeness
  need a separate integration design and tests; no LSP backend is assumed to
  exist in v2 today.

**Dependencies and optional check:** Audit the grammar, Lean toolchain, Lake,
and any corpus/dependency licenses and transitive closure under
[supply-chain.md](supply-chain.md); pin exact versions and hashes or image
digests at implementation, not floating toolchains. Lean projects select a
toolchain via `lean-toolchain` and may have `lakefile.lean` or
`lakefile.toml`, `lake-manifest.json`, source roots, and external packages.
Investigate a pack-owned `CheckSpec` only if a project can be checked in the
existing offline, read-only snapshot runner with all matching toolchains,
dependencies and build artifacts provisioned beforehand. Do not fetch or
execute project configuration on the host. A Lean check can elaborate and
typecheck proofs, unlike a syntax-only check, but is not a guarantee of
correctness (for example, `sorry` may be accepted). If the runner cannot
support this safely and reproducibly, leave `check_spec()` as `None` and
document the limitation rather than reporting a successful check.

**Proof and acceptance plan:**

1. Establish license-cleared, pinned corpora: small original multi-file Lake
   fixtures plus representative samples from
   [Lean 4](https://github.com/leanprover/lean4) and
   [mathlib4](https://github.com/leanprover-community/mathlib4). Record source
   revisions, licenses, toolchains and dependency setup; do not vendor code
   until reviewed. Include custom notation, tactics and imports, not just
   trivial theorem files.
2. Measure parser coverage and false-clean/false-error cases against the
   matching Lean toolchain; characterize unsupported constructs and block the
   pack if safe edit validation is not achievable. Audit dependency pins.
3. Run `zhao.sdk_testing.assert_conformance` and pack-specific tests for
   tolerant extraction, symbol paths, namespace/section scope, cross-file
   imports, shadowing and ambiguity. Report resolution precision and recall;
   require zero false-positive resolutions and conservative strict-rename
   refusal for uncertain or generated references.
4. Exercise live MCP indexing, outline/inspect/uses, byte-preserving theorem
   and definition edits, stale revisions, invalid-edit rejection and atomic
   rollback; compare cold and incremental graphs. If a check is offered,
   test offline dependency availability, diagnostics, failed-check rollback,
   missing toolchains and project-version mismatches. Missing prerequisites
   must be an explicit failure, never a successful check.

## 5. Coverage target: TIOBE top 20

**Target (operator, 2026-11-23):** support at least the TIOBE top 20 without
a core redesign. Assessment against the built architecture: the core is
language-neutral — graph schema (free strings: `lang`, `kind`, `name_path`),
pack registry + extension dispatch (`packs/__init__.py:119-132`), byte-range
splice + grammar-based validation (`write.py`), and a parameterized resolver
(`MapResolver` takes per-language `mapper`/`target_ids`, `resolve.py:283-310`).
Language-specific work is confined to packs + resolution analysis. Coverage
is therefore **incremental pack work, not structural** — with three honest
risk classes below.

Matrix (TIOBE, November 2026; grammar = tree-sitter availability):

| # | Language | Grammar | Path / notes |
|---|---|---|---|
| 1 | Python | solid | **shipped** (M1) |
| 2 | C | solid | pack; `#include` ≠ module import: include-path mapper, decl-vs-defn, header/TU model |
| 3 | Java | solid | pack; package/classpath source-root mapper, FQN resolution |
| 4 | C++ | solid | pack; namespaces/templates + C's header model; hardest scope semantics |
| 5 | C# | solid | pack; namespaces + `using`, project/solution source roots |
| 6 | JavaScript | solid | designed as one pack with TS (§2); only `.ts/.tsx` registered today (`typescript.py:60`) — `.js/.jsx` + JS semantics is near-term work |
| 7 | R | solid | pack; dynamic ⇒ conservative rules degrade to `resolved:false` |
| 8 | SQL | partial (dialects) | different symbol model (tables/views/procedures); dialect strategy required |
| 9 | Visual Basic | weak/community | LSP backend (§3) or reduced-fidelity extraction with explicit uncertainty |
| 10 | Go | solid | pack; package-path imports map cleanly onto `ExtractedImport` |
| 11 | Rust | solid | pack; modules/traits; macro-generated code flagged uncertain |
| 12 | PHP | solid | pack; dynamic, namespaces |
| 13 | Fortran | available (free-form; fixed-form weak) | pack with dialect caveat |
| 14 | Scratch | none (visual blocks, JSON projects) | **excluded by design** — not a text-editing target; not a redesign risk |
| 15 | Perl | available (context-sensitive) | LSP backend candidate; conservative refusal meanwhile |
| 16 | MATLAB | weak/community | LSP backend candidate |
| 17 | Assembly | partial (dialect-specific) | reduced-fidelity extraction; flat symbol model |
| 18 | Swift | solid/community | pack |
| 19 | Delphi/Object Pascal | community | LSP backend candidate |
| 20 | Dart | community/solid | pack |

TypeScript (#41) already ships — strategic (M6 port + web ecosystem), not
TIOBE-driven.

**Risk classes (why no redesign is needed):**
- **A. Import semantics differ** (C/C++ include paths, Java/C# source roots,
  Go package paths): `ExtractedImport` (module/names/source_names/alias) is
  expressive enough; the resolver's `mapper` is already a per-language
  callback. Mapper work, not schema change.
- **B. Symbol kinds beyond function/class/method** (interface, struct,
  trait, enum, namespace, type alias): `kind` is a free string; per-pack
  `name_path` conventions. No schema change.
- **C. No viable grammar** (Visual Basic, MATLAB, Delphi, Perl, Assembly
  dialects): the optional LSP backend (§3, M3+) is the designed answer;
  fallback is reduced-fidelity extraction with explicit uncertainty —
  never guessing (I2). Scratch is excluded (visual, not text).

**Historical v1 staging** (post-dogfooding; M2 focus unchanged). For v2
priorities, the [Lean plan](#41-lean-4-v2-plan) and rewrite rollout supersede
this ordering:
- Wave 1 (M3+): JavaScript completion, Go, Java, C, C++, C# — the
  solid-grammar top 10 minus Python.
- Wave 2 (M4+): Rust, PHP, R, Swift, Dart, Fortran, SQL (dialect strategy).
- Wave 3 (LSP-backend maturity): Visual Basic, Perl, MATLAB, Delphi,
  Assembly — or explicit reduced-fidelity packs.

Every pack ships a resolution-accuracy gate corpus (the M1 gate pattern,
[evaluation.md](evaluation.md)). The **zero-false-positive invariant is
universal**: a pack that cannot resolve conservatively reports
`resolved:false` / `scope_uncertain`; it never guesses.

**Redesign trigger:** if a language forces a change to the graph schema,
the splice contract, or surface semantics, that is a design review (M6
forum) — not an ad-hoc core edit.

## 6. Related

- [storage.md](storage.md) — extraction queries feed the graph.
- [edit-engine.md](edit-engine.md) — resolution, rename, scope checks.
- [tool-surface.md](tool-surface.md) — `where`/`uses`/`rename` semantics.
