# Elixir Language Pack (bug f6fc93e)

Status: draft v1 · Owner: Elixir arm · Fourth pack on the frozen contract
([language-packs.md](../language-packs.md), [language-abstraction.md](language-abstraction.md)).
Follows the Go pack's third-language validation pattern: spec → red
conformance tests → tree-sitter implementation. No core redesign; every
language-specific behavior lives behind `LanguagePack` capabilities, with two
surgical, language-neutral edits in `zhao/rename.py` / `zhao/rename_sites.py`
(§8) that the existing Python/TS/Go suites prove behavior-identical.

Grammar facts below are PROBED against tree-sitter-elixir 0.3.5 (pinned),
never guessed. Elixir nesting/alias/defp semantics are verified empirically
against Elixir 1.20.4 / OTP 29 (§3.4).

## 1. Scope

Symbols (per file, `name_path` conventions in §2):

- **Modules** — `defmodule X.Y do ... end`, including nested
  (`defmodule Turn` inside `MiraiRedux.Executive` → `MiraiRedux.Executive.Turn`)
  and multiple top-level modules per file (1:N file→module). Erlang-atom
  module names (`defmodule :m`) use the atom text as the name.
- **Functions** — `def` / `defp` / `defmacro` / `defmacrop` with arity:
  clauses of the same name and arity within a `defmodule` block merge into one
  symbol (first clause start → last clause end, including interleaved clauses).
  Clause heads with `when` guards, multi-line guard continuation
  (`defp f(x)\n when is_integer(x) do`) and one-liner `do:` bodies are one
  clause each — never split by the extractor.
- **Module attributes** — value-binding `@name value` (e.g. `@task_sup`,
  `@max_delay_ms`) become symbols. Compile/doc metadata attributes are NOT
  symbols: doc, moduledoc, typedoc, spec, type, typep, opaque, behaviour,
  callback, macrocallback, impl, compile, derive, enforce_keys,
  before_compile, after_compile, after_verify, on_load, external_resource,
  dialyzer, vsn. `@behaviour X` additionally emits a module edge (§4).
- **ExUnit tests** — in a module that explicitly `use`s `ExUnit.Case`, each
  static `test "name"` call (block `do` or one-line `do:`) becomes a
  `test` symbol and owns the refs inside its exact body. A static
  `describe "scope"` (the one level ExUnit accepts; a nested describe is a
  compile error and its subtree stays inert) qualifies the name as
  `describe <scope>/test <name>`; `describe` itself is a scope, not a
  symbol. Dynamic/interpolated names, custom case templates, `setup` and
  `@tag` stay module-level (§5).

Out of scope v1 (reported, never guessed): macro-generated definitions from
`use` (Plug.Router routes), `defstruct`/`defprotocol` bodies, `quote`-internal
structure, umbrella `apps/` layouts.

## 2. Symbol model

| Elixir | name_path | kind | body range |
|---|---|---|---|
| `defmodule A.B` | `A.B` (nested: full dotted concatenation) | `module` | do_block contents between `do`/`end` |
| `def f/defmacro f` | `A.B/f/2` | `function` / `macro` | §2.1 |
| `defp f/defmacrop f` | `A.B/f/2` | `functionp` / `macrop` | §2.1 |
| `@name value` | `A.B/@name` | `attribute` | the value expression |

The dotted module is ONE name_path segment: `A.B/C/f/1` never exists.
This makes the frozen rule-1 scope-prefix check model Elixir module
isolation exactly (a nested module's refs never prefix-match the parent
module's functions; verified, §3.4 t2). `where("A.B")` exact-matches a
module; `where("f/2")` last-segment-matches every `f/2`; the arity suffix
keeps `f/1` and `f/2` distinct symbols. A bare name also matches its arities:
`where("f")` returns every `Mod/f/<arity>` (trailing all-digit-segment rule,
§8), and `where("B")` matches the tail of dotted module `A.B` (bug 4558b2a);
exact name_path matches rank first.

`def` and `defmacro` clauses of the same name/arity merge to one symbol
(Elixir separates macro/function namespaces; the merge is a documented
approximation — USES-driven rename covers both clause sets either way).
`defp` + `def` of the same name/arity within a block is a compile error in
Elixir. Each subsequent `defmodule Foo` redefines the module in Elixir.
Zhao indexes each block and groups its function clauses within that block.
Repeated paths such as `Foo` and `Foo/a/1` have separate records and byte
ranges. Each attribute assignment (`@name value`) is also its own record with
its own byte range: repeated `@tag`/`@value`/`@impl` forms are separate
expressions, never one span reaching across intervening definitions, so
`Foo/@tag` can have several records. DECISION (bug c749e95): module records
are NOT merged into a span list — the raw duplicates stay and every
structural gate refuses downstream: same-file edits on a duplicated path
(module, function clause across blocks, or a repeated attribute) return
`ambiguous_target` with every candidate, and references with duplicate
eligible targets remain unresolved. Gates address one file, so a module
duplicated ACROSS files is a separate record per file: reads show both, refs
to the duplicated name still refuse to bind (zero-FP), and a structural op
touches only the named file's record. This follows the duplicate-definition
convention of the other packs. Attribute occurrence ranges changed the
extraction stamp (now 6): an older store clears every Elixir content hash
once on open, so the next index re-extracts those files instead of trusting
offsets written by the merged-attribute extractor. No new table is added.

### 2.1 Function body range

One clause's body: the contents between `do`/`end` (do-block clause), or the
`do:` pair VALUE expression (one-liner clause). A multi-clause symbol's body
spans first-clause-body → last-clause-body, covering intermediate clause
heads: `replace_body` on a multi-clause function rewrites the whole
implementation while keeping the first clause's head. Elixir indents with 2
spaces — pass `indent="  "` to replace_body (the engine default is 4).

## 3. References

Refs extracted (kind `call` unless noted), all dot-free (the shared core
refuses dotted targets):

1. **Local calls** `fun(args)` — target is the module-qualified name_path
   with the module's dots encoded away, `MiraiRedux__Alarm/normalize_at/1`
   (identity for single-segment modules, `Helper/double/1`; a bare call
   outside any `defmodule` degrades to `fun/<k>` and gets no site), where
   k = explicit arguments (a trailing keyword list counts as ONE argument,
   a `\\` default parameter counts as ONE declared parameter) + 1 when the
   call is the right operand of `|>` (pipe injects the piped value) + 1
   when the call has a `do` block (do-block sugar is a trailing `do:`
   keyword). The dot-free form is load-bearing: the frozen core refuses
   ANY dotted target (resolve.py `.` pre-check), and rule 1's scope-prefix
   check only covers refs inside the same function's own scope path, so a
   SIBLING call can never resolve through rule 1 — the dot-free target
   plus a per-call `local:` virtual site (§5) resolves bare calls through
   rule 2 instead. Clause heads emit a ref on the NAME identifier (the
   same dot-free np target, in_symbol = the function) so all clauses are
   USES sites of their symbol — this is what makes rename cover every
   clause head.
2. **Qualified calls** `Mod.fun(args)` — target is the dot-free encoding
   `<written-qualifier>__<fun>/<k>` (e.g. `Tools__dispatch/3`,
   `MiraiRedux__Tools__dispatch/3`, `:gen_statem__call/2`); the `__` form
   never matches a same-file symbol, so rule 1 cannot mis-bind it and rule
   1's import-conflict check cannot fire on it (Go pack precedent). The
   function name may be an `operator_identifier` (`Kernel__++/2`).
3. **Function captures** `&Mod.fun/2` / `&fun/2` — same targets as 1/2 with
   the arity taken from the capture text (so a LOCAL capture `&fun/2` also
   carries the full module-qualified target and gets a `local:` site, §5).
   `&var`-style and `&fun.(x)` captures are variable captures: no ref.
4. **`__MODULE__` refs** — every `__MODULE__` identifier occurrence (bare
   argument, struct `%__MODULE__{}`, interpolation) emits a ref with target
   `__MODULE__` that resolves to the current module's symbol through the
   import hop (§5). `%Mod.Name{}` struct names are NOT refs (recall gap).
5. **Dynamic calls** — `var.fun(args)` (dot left is a lowercase identifier
   that is not `__MODULE__`) and `fun.(args)` (anonymous function call) are
   `attribute_call` refs: stored, reported unresolved, never guessed.
   A dot access with NO argument list and no do block is not dispatch:
   `X.f(a).g` (dot left is a call), `var.field`, `&N.field` and
   `@attr.field` are map/struct reads — NO ref, and the walk descends into
   the left side so the inner call or attribute read is still extracted
   (bugs 557e08d, 6b773e7); `X.f(a).g(b)` is dispatch and stays
   `attribute_call`. Bare 0-arity no-paren calls are plain identifiers in the
   grammar: not refs (documented recall gap).
6. **Auto-import suppression (bug 5f38e6d, issue #22)** — a bare call or bare
   capture of a name Elixir auto-imports into every module (`Kernel` +
   `Kernel.SpecialForms` + the def-macros: `if`, `unless`, `case`, `cond`,
   `with`, `try`, `receive`, `quote`, `super`, `to_string`, `is_nil`,
   `is_binary`, `is_integer`, `elem`, `inspect`, `self`, `raise`, `struct`,
   `defstruct`, …) is NOT emitted as a call ref — it can only dispatch to the
   runtime, never to a repo symbol. Guard (zero-FP): if the enclosing module
   DEFINES that plain name (local defs shadow auto-imports) the ref stays and
   resolves exactly as before. The decision runs after the whole walk, so a
   def below the call still counts.
7. **External remote calls (bug 5f38e6d, issue #22)** — a qualified call or
   remote capture whose RESOLVED module is a known Elixir stdlib / common-dep
   top-level module (`Enum`, `String`, `DateTime`, `GenServer`, `Logger`,
   `Jason`, …) or an Erlang atom (`:gen_statem`) is emitted with kind
   `external_call`. The import site stays, so a repo that genuinely defines
   that module still resolves — resolved wins over the external label. An
   unresolved `external_call` is EXTERNAL, not a broken call: `status` counts
   it in `external` (excluded from `unresolved`), `diagnostics` returns it in
   a separate `external` list, and the index report's `unresolved` skips it.
   Diagnostics print stored ref targets in name_path format
   (`Ledger__FollowThrough/sheelf/1` → `Ledger.FollowThrough/sheelf/1`) via
   the pack's `display_target_name`; storage stays dot-free (the frozen core
   refuses dotted targets).

Import SITES (real, for IMPORTS edges — `names` stay empty so they are
inert for resolution): `alias <target>` (+ grouped expansion, one site per
short name, alias field = the bound short name), `use M`, `require M`,
`import M`, `@behaviour M`. Grouped `alias P.{A, B}` and nested-group
`alias P.Q.{A, B}` expand to A→P.A, B→P.B and A→P.Q.A, B→P.Q.B.

## 4. Alias scoping (verified against Elixir 1.20.4)

| rule | result |
|---|---|
| aliases bind per module, visible module-wide (zhao file-wide model) | frozen zhao semantic; late aliases after defs work (semantic_memory.ex:407) |
| syntactically nested defmodule inherits the enclosing module's aliases | t1 ✓ |
| after `defmodule Inner` (nested), the ENCLOSING module binds `Inner` → full name | t5 ✓ |
| nested module can call the PARENT by short name | t7 ✗ (no binding) |
| unbound single-segment qualifier (`Jason.encode!`) = top-level module | t6 ✓ |
| dotted multi-segment qualifier (`MiraiRedux.Tools.dispatch`) = absolute | t3 ✓ |
| variables cannot shadow aliases (capitalized) or parenthesized calls | grammar-guaranteed |

Duplicate short-name bindings to DIFFERENT modules inside one module make
every call with that qualifier unresolved (zero-FP refusal); re-aliasing to
the same module is idempotent.

## 5. Resolution rules

The frozen core engine (`resolve._resolve_core` rules 0a/0b/0c/1/2) is used
unmodified. The pack supplies `analyze` / `module_candidates` / `map_module`
/ `target_ids`:

- **Virtual import sites** (Go pack precedent): every call/capture ref
  except single-segment clause-head refs and single-segment attribute reads
  (see (d) below) gets a per-call site scoped to its own byte range, in two
  flavors. A QUALIFIED call, qualified capture or `__MODULE__` ref gets
  `(module = resolved module, names = [encoded target], source_names = [full
  target name_path], alias = written qualifier)`. A BARE local call, local
  `&fun/k` capture, or dotted-module head/read gets the per-call LOCAL site
  `(module = the current module, names = [dot-free target], source_names =
  ["local:" + full target name_path])` — the `local:` marker is
  `zhao.packs.elixir_resolve.LOCAL_HOP`; it tells `target_ids` the hop is a
  same-module bare call, not a qualified one. Rule 2 maps the module and
  calls `target_ids` with the full (dotted) name_path.
- **`module_candidates(file, module)`** — conservative dotted→path
  candidates, NO mix project knowledge: for module `A.B.C` the snake_case
  tails `a/b/c.ex`, `a/b.ex`, `a/c.ex`… (every suffix start) under each
  ancestor directory of the importing file, plus `lib/` and `test/support/`
  bases. Erlang atoms (`:m`) yield `[]`. Selection is the shared
  exactly-one-present rule (I2): ambiguity refuses, externals with no
  present candidate stay unresolved. Single-segment modules DO generate
  candidates (Elixir has no stdlib marker); the name_path match in
  `target_ids` keeps this FP-free.
- **`target_ids(file, name)`** — `name` is the full target name_path with
  the CALL's arity. It (a) refuses module-private targets (`functionp` /
  `macrop`) on QUALIFIED hops only (a qualified call can never reach a
  defp — verified t4, even same-module; a `local:`-marked hop is the
  module's own bare call and MAY reach a defp, verified against Elixir
  1.20); (b) applies **default-arity matching**: a call of arity k
  resolves to the declared `name/N` (N > k) only when EVERY parameter
  position k+1..N has a `\\` default in the declaration — e.g.
  `HotLoad.load(server)` (k=1) → `MiraiRedux.HotLoad/load/2` because
  `timeout \\ 300_000` defaults position 2; ambiguous N candidates refuse;
  (c) falls back to exact `plain_ids(file, name)`.
- **Bare calls resolve through rule 2, not rule 1** — a bare call (or local
  capture) carries the dot-free module-qualified target and a `local:` site,
  so it resolves when the CURRENT module maps to its own conventional file
  (`module_candidates` → exactly-one present → rule 2). Consequences:
  (a) bare default-skipping calls (k < N) DO resolve when the module maps —
  `target_ids`' default-arity jump applies to `local:` hops too;
  (b) bare calls and captures in syntactically nested modules, and in files
  whose name does not follow the snake_case-module convention, stay
  unresolved: those modules have no own conventional file for the mapper
  (recall gap §11);
  (c) the defp/defmacrop privacy refusal in `target_ids` applies ONLY to
  qualified hops — a `local:` hop is the same module calling itself and may
  reach a defp (verified against Elixir 1.20);
  (d) clause-head refs and attribute reads resolve WITHOUT a site when the
  module is single-segment (rule 1: `np == t`, the ref's enclosing scope
  path prefixes the candidate's — true inside a function body and for a
  clause head, whose in_symbol is the symbol itself; the encoded target is
  the identity there). When the module np is DOTTED the encoded target can
  never np-match (rule 1 gives zero candidates and its import-conflict
  refusal is never reached), so heads and reads switch to a `local:` site
  and resolve through rule 2 like every bare call. A read at module-body
  level has no such scope, so it stays unresolved in single-segment
  modules (recall gap §11). One further caveat, reported never guessed:
  for single-segment modules a VISIBLE `local:` hop binding the SAME
  target makes rule 1's import-conflict check refuse first — so a
  recursive bare call, and the clause-head refs that see that hop
  (self-recursion, or a bare call at module-body level), stay unresolved;
  dotted modules (the real-corpus shape) cannot hit this path because
  their targets never np-match.
- **Scope model** — `Bindings.functions` carries one pseudo-scope per
  defmodule body (range = the do_block) plus one scope per def clause
  (params). The module pseudo-scope keeps both flavors of virtual site
  (`local:` included) module-local: a module-level site in module A is
  invisible to refs in a sibling module B of the same file
  (two-modules-per-file safety), while nested modules DO see the enclosing
  module's sites (t1 semantics). Rule 0a/0b/0c never fire for Elixir
  (targets are arity- or `__`-encoded and can never equal a plain binding
  name) — a documented no-op, kept to preserve the duck-typed Bindings
  contract.
- **Module-body-level refs** (macro blocks: `setup`/`describe`/`route` do
  bodies, attribute values) get in_symbol = the module symbol; an ExUnit
  `test` body is the exception — its module-owned refs move to the `test`
  symbol (§1). Their bare calls and captures carry `local:` sites too, so a
  same-module bare call resolves through rule 1 (single-segment modules) or
  the `local:` hop (dotted modules), including test modules in `.exs`:
  `module_candidates` proposes `.exs` files (bug 9fae8d0) and indexed
  defmodules are consulted first. Qualified calls there resolve normally.

## 6. Rename rules

`preview_rename` / `apply_rename` are used unmodified with two generic edits
(§8). Function rename covers: the definition name (first clause), every
OTHER clause head (clause-head refs are USES sites), all resolved callers
(bare and qualified), and `&fun/arity` captures (the capture ref's byte
range contains the plain name). `read.uses` filters those clause-head spans
from caller lists (issue #43: a definition head is not a use of itself),
while the indexed refs stay for rename. Multi-clause merge means ONE symbol
= ONE rename. Deleting such a merged symbol is refused as `ambiguous_target`
(its range can cover neighbours between clauses). Anything dynamic —
`var.fun(...)` attribute_calls, apply/3,
`String.to_atom`-derived module calls, macro-generated route functions —
has no USES edge, so its occurrences surface as `scope_uncertain`
(`unresolved_occurrence`) in strict mode and as warnings in non-strict
mode: never silently renamed, never guessed. Module rename and attribute
rename work over their symbols (`A.B/@name`): attribute reads are refs
(§3.1 note) so they rename too; module rename rewrites the `defmodule` name
and qualified dotted callers, but NOT `__MODULE__` occurrences (they are
name-independent — their USES sites carry no matching identifier text and
are skipped, by design).

Module rename (bug 2504510): the walk emits ONE module ref per alias token
in reference position — `alias Foo` (directive arg, absolute; `as: X` binds
a name, never a ref), `use`/`import`/`require`/`@behaviour`/`@impl` args,
`Foo.a(1)` and `&Foo.a/1` qualifiers, `%Foo{}` structs (incl. clause-head
patterns), bare module values — targeting `mod:<dotfree name_path>` with a
per-token virtual import site (`zhao/packs/elixir_modrefs`). Rule 0c is a
no-op for the prefixed target; grouped `alias P.{A, B}` refs the prefix
only. Dotted tokens rewrite only the segment the module's own `defmodule`
writes, so a nested `Outer.Inner` rename keeps the `Outer.` prefix in
cross-file `alias Outer.Inner`. For module renames the strict scan also
covers EVERY indexed `.ex`/`.exs` file (`zhao/elixir_modrename`):
whole-word occurrences of the name_path or its last segment that no site
covers — unmappable module paths, rebound short uses, strings, comments —
refuse as `unresolved_module_occurrence`, never a silent partial rename.

## 7. default_check

`mix compile --warnings-as-errors`, run with `MIX_ENV=test` against a TEMP
COPY of the project (never the live tree — Mirai hot-loads her own code; a
compile artifact in the live tree is a behavioral change). The check runner
is not part of this card (no pack implements one yet); the spec pins the
command so a future runner consumes it unchanged. Interim post-edit
validation is the engine's grammar reparse (`validate` / `diagnostics`).

## 8. Core edits (surgical, language-neutral)

1. `zhao/rename.py`: the rename identifier for `A.B/f/2` is `f`, not
   `f/2`; the new name_path preserves scope + arity
   (`A.B/g/2`). Implemented as a generic trailing-arity-segment rule — a
   name_path whose last `/` segment is all digits (an arity) renames the
   second-to-last segment. Python/TS/Go name_paths never end in an
   all-digit segment (identifiers cannot be all digits), so their behavior
   is provably identical.
2. `zhao/rename_sites.py`: `definition_range` / `module_bound_names` learn
   the Elixir node shapes (def-call name extraction, `@attr` unary
   operator, defmodule) and dispatch Elixir binding analysis; the
   `_DEF_TYPES` union gains the Elixir call forms.
3. Module refs (bug 2504510): `reference_name_range` gains an optional pack
   hook `reference_segment_range(node, old, own)` (getattr-dispatched like
   `parse_path`; Python/TS/Go unchanged) selecting the rewritten segment of
   a dotted alias token from the definition's own written name;
   `_uncertainty` coverage becomes overlap-based (other packs' sites hold
   `old`'s exact bytes, so overlap == equality there); `preview_rename`
   merges the repo-wide Elixir module scan before the strict gate, and the
   extraction stamp bumps to 4.

## 9. Acceptance cases (real corpus, path:line from the verified inventory)

Corpus: `~/projects/mirai-agent-redux` (read-only). Conformance corpus
mirrors these shapes hermetically; validation indexes the corpus itself.

| case | source | must |
|---|---|---|
| grouped alias + nested module | mirai_redux/executive.ex:16-22 | `MiraiRedux.Executive` + `MiraiRedux.Executive.Turn` symbols; alias expands Context/Scrub/ToolCall/Wire |
| two modules per file | mirai_redux/gateway.ex:1,156 | two module symbols, refs in each stay module-local |
| multi-clause defp with guards | mirai_redux/alarm.ex:246-272 | ONE `MiraiRedux.Alarm/normalize_at/1` symbol; 4 clause-head refs; bare calls resolve through the `local:` hop (§5) (alarm.ex:141,255) |
| multi-line guard continuation | mirai_redux/tools.ex:513-524 | one symbol, head+guard not split |
| default args, qualified caller | mirai_redux/hot_load.ex:47 + tools.ex:619 | `MiraiRedux.HotLoad/load/2`; `MiraiRedux.HotLoad.load(server)` (k=1) resolves via default-arity matching |
| late alias | mirai_redux/semantic_memory.ex:407 | Bookmarks/Repair bind for later calls |
| remote captures | mirai_redux/life.ex:44-46 | `&Executive.respond/2` etc. resolve through the alias hop |
| `__MODULE__` | mirai_redux/store.ex:14-15, immune.ex:22 | `__MODULE__` refs resolve to the module symbol |
| dynamic dispatch | mirai_redux/identity.ex:73-84 | `reader.stat` stays attribute_call, unresolved |
| heredoc traps | mirai_redux/store.ex:30-32 | no refs from doc prose |
| module atoms as values | mirai_redux/hot_load.ex:39 | `@stable_core [MiraiRedux.HotLoad, …]` emits module refs, no call/arity refs (#2504510) |
| Erlang + Kernel | mirai_redux/life.ex:62, executive/context.ex:49-54 | `:gen_statem.start_link`, `Kernel.++` marked `external_call`, no crash (§3.7) |

Validation symbols (where/uses/impact): `MiraiRedux.HotLoad.load/2`,
`MiraiRedux.Relay.Unsent.note/2`, `MiraiRedux.Executive.Turn`,
`MiraiRedux.Life.Hand`, `MiraiRedux.Alarm.normalize_at/1` (defp + guards).

## 10. Conformance + gates

- `tests/m3/test_pack_conformance.py`: Elixir runs five scenarios —
  import_binding (alias-qualified call), default_arity (call arity k < N
  where positions k+1..N all default), arity_refusal (call arity ≠ declared
  arity and no default: refuse), ambiguous_refusal (the ambiguous ALIAS
  case: `alias Helper` + `alias Other.Helper` binds one short name to two
  modules in one module, so every `Helper.`-qualified call is an unresolved
  attribute_call), unsupported_import (external module, no present
  candidate) — asserting zero-FP, resolved⇔USES, and bulk==incremental (the
  bulk case runs on import_binding and ambiguous_refusal).
- `tests/m3/test_elixir_diagnostics_noise.py` (bug 5f38e6d, issue #22) pins the
  noise budget: auto-import bare calls are not emitted, stdlib/dep remote
  calls are `external_call` and excluded from the unresolved counts
  (status/diagnostics/index report), diagnostics print name_path target
  names, a locally-shadowed Kernel name still resolves, and a misspelled
  plain-local call stays unresolved.
- `tests/m3/test_elixir_reopen.py` covers repeated module definitions,
  block-local function and attribute ranges, ambiguous edits, and unresolved
  `__MODULE__` references when the module path is duplicated (bug 7730be8).
- `tests/m3/test_elixir_reopen_gates.py` pins the rest of the §2 decision
  (bug c749e95): delete / insert_adjacent / batch on a reopened module path
  refuse `ambiguous_target` with all block candidates; an adjacent insert
  may not create a new duplicate module record (`collision`); the cross-file
  reopen shows both records, keeps qualified refs unresolved (zero-FP) and
  edits only the named file.
- `tests/m1/test_pack_elixir.py`: pack-level contract tests (symbol
  extraction, refs, import sites, tolerant bad syntax) mirroring
  test_pack_python.py, plus the §9 trap cases.
- Full suite `uv run python -m pytest -q` green (Python/TS/Go unchanged).
- Read-only corpus validation with the §9 table and the 5-symbol
  where/uses/impact report.

## 11. Known recall gaps (all reported as unresolved refs, never guessed)

Bare calls and captures inside modules that do not map to their own
conventional file (nested defmodules, non-snake_case file names); bare
0-arity no-paren calls; attribute reads at module-body level
(§5); recursive bare calls and the clause-head refs that see their `local:`
hop (§5, rule-1 import conflict); qualified calls to modules nested inside
another module's defmodule (the nested module has no own file, so the
path-based mapper cannot find one — the symbol exists in `where`/`outline`
but the call stays unresolved; corpus has none); `%Mod.Name{}` struct-name
references; `alias __MODULE__.Sub`; umbrella `apps/` layouts;
macro-generated definitions (use Plug.Router routes); `import M`
binds nothing (its site keeps `names` empty), so a function imported from
another module and called bare stays unresolved (corpus has none).

## 12. Behaviour-callback dispatch synthesis (bug 7c53251)

`GenServer.call(server, req)` carries no textual reference to the module
that answers it, so raw static extraction gave every `handle_call/3` an
empty caller layer (`mix xref` has no function-level runtime-dispatch view
either). The walk now records dispatch sites in `visit_qualified` and emits
synthetic call refs AFTER the walk (`DispatchSynth.emit`,
`zhao/packs/elixir_dispatch.py`): dot-free target + `local:` virtual site,
the bare-call encoding, so rule 2 resolves them like any own-module hop.

Qualifier (alias-expanded) selects the family — `GenServer`/`:gen_server`
(server) and `GenStateMachine`/`:gen_statem` (statem). Callback mapping:
`call`→`handle_call/3` | `handle_event/4`+`handle_event_call/5`;
`cast`→`handle_cast/2` | `handle_event/4`+`handle_event_cast/3`;
`stop`→`terminate/2` | `terminate/3`; `start`/`start_link`/`start_spawn`→
`init/1` (the MODULE argument: server family position 0, gen_statem name-
first forms positions 0/1). `gen_statem.reply`/`send` answer pending
events, not dispatch entries.

Receiver rules (zero fabrication):

- `__MODULE__` or an alias expanding to the enclosing module proves
  self-dispatch — synthesized with no directive required;
- variables, calls, `{:via/:global, ...}` tuples and piped receivers are
  opaque: synthesized only when the enclosing module carries the family's
  `use`/`@behaviour` marker anywhere in the module body (the API-module
  convention that its client fns call their own server);
- a syntactically FOREIGN receiver module (`GenServer.call(Store, x)` from
  another module) is refused: the ordinary `Store__...` ref stays
  unresolved and honest — no cross-file attribution without the target's
  own markers (recall gap §11 applies);
- every emitted target must exist as a module symbol (no unresolved-ref
  noise in `diagnostics`); multi-candidate gen_statem targets are emitted
  only for the defined ones.

`handle_info/2` gets NO synthetic callers: senders address pids
(`send(pid, msg)`, `pid ! msg`), never a statically named module — the
verified corpus contains no `Mod ! msg` form. Renames are untouched: the
synthetic ref's range is the `GenServer.call(...)` node, whose referenced
identifier (`call`) never matches the callback's old name, so it is neither
a rewrite site nor an uncertainty occurrence. `ELIXIR_EXTRACT_STAMP` 5
re-extracts pre-fix Elixir files. Pins: `tests/m1/test_elixir_gen_dispatch.py`.
