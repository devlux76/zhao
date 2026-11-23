# M0 Test Spec — Thesis Spike

Status: draft · Owner: orchestrator · Tests implement [m0.md](m0.md).
Protocol: **red first** — every test must fail before the implementation exists
(ImportError or assertion), then pass after. Suite is hermetic (no network, no
services; Qdrant local mode, Ladybug embedded, tmp paths).

## 1. Fixtures (tests/conftest.py)

- `sample_source` — bytes:
  ```python
  def add(a, b):
      return a + b

  def greet(name):
      return "hi " + name
  ```
- `tmp_db` — a tmp_path-based path string for Ladybug / Qdrant local stores.

## 2. parser — tests/test_parser.py

| Case | Given | When | Then |
|---|---|---|---|
| find present | sample_source | find_function(tree,"add") | Symbol name="add", kind="function"; range covers whole def; body range covers `return a + b` only (excludes `def add(a, b):`) |
| find absent | sample_source | find_function(tree,"nope") | None |
| ambiguity | source with two top-level `def dup():` | find_function(tree,"dup") | raises AmbiguousTarget |
| ambiguity mixed | one `@cache`-decorated `dup` + one plain `dup` | find_function(tree,"dup") | raises AmbiguousTarget (decorated+plain counted alike) |
| body excludes signature | sample_source | inspect sym.body | body.start_byte > signature end; body bytes == b"return a + b" (stripped of leading indent) |
| tolerant parse | b"def broken(:" | parse(...) | returns a Tree (no raise); validate flags it |

## 3. edit — tests/test_edit.py

| Case | Given | When | Then |
|---|---|---|---|
| basic replace | sample_source, add sym | replace_body(..., "return a - b") | result parses; body now `return a - b`; signature unchanged |
| byte preservation (property) | random valid fn source + **independently generated** new body (lengths may differ) | replace_body | prefix `out[:body.start]` == source prefix; suffix compared at the **shifted offset** `out[len(out)-(len(source)-body.end):]` == `source[body.end:]` (I1 holds for length-changing splices) |
| re-indent | new_body with relative indent (multi-line) | replace_body | lines re-indented to body column; relative indent preserved |
| line endings | CRLF source | replace_body | CRLF preserved outside the splice (suffix compared at shifted offset) and within it |
| empty body | new_body="" | replace_body | valid splice; I1 bytes preserved (suffix at shifted offset); parse-validity NOT asserted (empty body is invalid Python; that is validate's concern) |
| decorated fn | `@cache` above a top-level def | find_function + replace_body | symbol found; range includes decorator; decorator + signature byte-identical after replace |
| mid-line body | `def f(): pass` (body starts mid-line) | replace_body with multi-line body | first line spliced mid-line; continuation lines use the indent unit; I1 holds; parses |

Property test uses Hypothesis; generate small valid Python functions and
single/multi-line replacement bodies. **The original body and the replacement
body are drawn independently** so length-changing splices are exercised; I1
suffix comparisons use the shifted offset (a splice changes file length, so
absolute source offsets are invalid for the suffix).

## 4. validate — tests/test_validate.py

| Case | Given | When | Then |
|---|---|---|---|
| valid | sample_source | validate | ok=True, errors=[] |
| syntax error | b"def broken(:" | validate | ok=False, errors non-empty (I5) |
| error range | b"x = = 1" | validate | errors[0] is a Range within source bounds |

## 5. graph (Ladybug smoke) — tests/test_graph.py

| Case | Given | When | Then |
|---|---|---|---|
| schema + upsert | tmp_db | open_graph, init_schema, upsert_symbol | no error; symbol queryable |
| impact layers | add_use(a,b), add_use(b,c), add_use(a,d) | impact("c", depth=3) | layers reflect users-of-users of c (b then a), deduplicated |
| depth bound | chain a→b→c→d | impact("d", depth=1) | only direct users layer; deeper excluded |
| unknown endpoint | add_use with a never-upserted name | add_use | raises ValueError (no silent no-op) |
| cycle dedup | a↔b cycle | impact("b", depth=5) | terminates; [["a"]]; start not re-listed |

## 6. vectors (Qdrant local smoke) — tests/test_vectors.py

| Case | Given | When | Then |
|---|---|---|---|
| upsert + search | tmp_db, 3 vectors | upsert_vectors then search_vectors(query nearest to id 1, k=1) | top result id==1 |
| collection create | empty store | upsert_vectors | collection auto-created; search works |
| ordering | distinct vectors | search k=3 | results nearest-first by score |
| length mismatch | ids longer than vectors | upsert_vectors | raises ValueError; nothing stored |

## 7. Hermetic / hygiene

- No network calls; Qdrant `QdrantClient(path=...)` local mode; Ladybug embedded.
- All stores under tmp_path; nothing written outside the test tmp dir.
- Deterministic; no sleeps/polling.

## 8. Red-first evidence

Before implementation, run `uv run pytest` and record the failure output
(collection errors / ImportError). After implementation, record the green run
with pass counts. Both go in the sprint report.
