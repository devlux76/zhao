"""#213: TypeScript `replace_body` accepts whole definitions, braced blocks and
bare statement lists, with indentation derived from the original symbol."""

from pathlib import Path

import pytest
from zhao.read import Repo

from zhao.journal import open_repo_journal, undo_batch
from zhao.read import indexed_outline
from zhao.write import apply_replace_body, preview_replace_body
from zhao.write_batch import apply_batch

MATH_TS = b"export function add(a: number, b: number, c: number = 0) {\n  return a + b + c\n}\n"
BOX_TS = b"class Box {\n  add(a: number): number {\n    return a\n  }\n}\n"
ARROW_BLOCK = b"export const g = (a: number, b: number) => {\n  return a + b\n}\n"
ARROW_EXPR = b"export const f = (x: number) => ({ id: x })\n"


@pytest.fixture
def ts_repo(build_indexed):
    ns = build_indexed({
        "math.ts": MATH_TS,
        "box.ts": BOX_TS,
        "arrow_block.ts": ARROW_BLOCK,
        "arrow_expr.ts": ARROW_EXPR,
    })
    return Repo(graph=ns.g, root=ns.repo)


def test_full_definition_with_export_replaces_whole_symbol(ts_repo):
    code = "export function add(a: number, b: number) {\n  return a + b\n}"

    preview = preview_replace_body(ts_repo, "math.ts", "add", code)

    assert preview.ok is True, preview.validation.errors
    assert preview.validation.ok is True
    assert preview.new_source == b"export function add(a: number, b: number) {\n  return a + b\n}\n"


def test_full_definition_without_export_keeps_export(ts_repo):
    code = "function add(a: number, b: number) {\n  return a + b\n}"

    preview = preview_replace_body(ts_repo, "math.ts", "add", code)

    assert preview.ok is True, preview.validation.errors
    assert preview.validation.ok is True
    assert preview.new_source == b"export function add(a: number, b: number) {\n  return a + b\n}\n"


def test_body_with_braces_matches_original_indentation(ts_repo):
    preview = preview_replace_body(ts_repo, "math.ts", "add", "{\n  return a + b + c + 1\n}")

    assert preview.ok is True, preview.validation.errors
    assert preview.validation.ok is True
    assert preview.new_source == MATH_TS.replace(b"return a + b + c", b"return a + b + c + 1")
    assert b"\n    }" not in preview.new_source
    assert b"\n      return" not in preview.new_source


def test_bare_statement_list_is_wrapped_in_braces(ts_repo):
    preview = preview_replace_body(ts_repo, "math.ts", "add", "return a + b + c + 1")

    assert preview.ok is True, preview.validation.errors
    assert preview.validation.ok is True
    assert preview.new_source == MATH_TS.replace(b"return a + b + c", b"return a + b + c + 1")


def test_bare_multi_statement_list_keeps_relative_indent(ts_repo):
    preview = preview_replace_body(ts_repo, "math.ts", "add", "const s = a + b\n  return s + c")

    assert preview.ok is True, preview.validation.errors
    assert preview.validation.ok is True
    assert preview.new_source == (
        b"export function add(a: number, b: number, c: number = 0) {\n"
        b"  const s = a + b\n"
        b"    return s + c\n"
        b"}\n"
    )


def test_exact_round_trip_stays_the_identity(ts_repo):
    _rev, symbols = indexed_outline(ts_repo, "math.ts")
    sym = next(s for s in symbols if s["name_path"] == "add")
    body = MATH_TS[sym["body_start"] : sym["body_end"]].decode("utf-8")

    preview = preview_replace_body(ts_repo, "math.ts", "add", body)

    assert preview.ok is True, preview.validation.errors
    assert preview.bytes_changed == 0
    assert preview.new_source == MATH_TS


def test_other_name_refuses_name_mismatch(ts_repo):
    preview = preview_replace_body(
        ts_repo, "math.ts", "add", "export function sub(a: number) {\n  return a\n}"
    )

    assert preview.error_code == "name_mismatch"
    assert (ts_repo.root / "math.ts").read_bytes() == MATH_TS


def test_broken_body_refuses_syntax_rejected(ts_repo):
    preview = preview_replace_body(ts_repo, "math.ts", "add", "return (")

    assert preview.ok is False
    assert preview.error_code == "syntax_rejected"


def test_method_body_keeps_class_indentation(ts_repo):
    preview = preview_replace_body(ts_repo, "box.ts", "Box/add", "return a + 1")

    assert preview.ok is True, preview.validation.errors
    assert preview.validation.ok is True
    assert preview.new_source == b"class Box {\n  add(a: number): number {\n    return a + 1\n  }\n}\n"


def test_method_body_with_braces_keeps_class_indentation(ts_repo):
    preview = preview_replace_body(ts_repo, "box.ts", "Box/add", "{\n    return a + 2\n  }")

    assert preview.ok is True, preview.validation.errors
    assert preview.validation.ok is True
    assert preview.new_source == b"class Box {\n  add(a: number): number {\n    return a + 2\n  }\n}\n"


def test_arrow_block_body_accepts_bare_statements(ts_repo):
    preview = preview_replace_body(ts_repo, "arrow_block.ts", "g", "return a - b")

    assert preview.ok is True, preview.validation.errors
    assert preview.validation.ok is True
    assert preview.new_source == b"export const g = (a: number, b: number) => {\n  return a - b\n}\n"


def test_arrow_expression_body_replaces_expression_verbatim(ts_repo):
    preview = preview_replace_body(ts_repo, "arrow_expr.ts", "f", "({ id: x, n: 1 })")

    assert preview.ok is True, preview.validation.errors
    assert preview.validation.ok is True
    assert preview.new_source == b"export const f = (x: number) => ({ id: x, n: 1 })\n"


def test_arrow_full_statement_replaces_whole_const(ts_repo):
    code = "export const f = (x: number) => {\n  return { id: x }\n}"

    preview = preview_replace_body(ts_repo, "arrow_expr.ts", "f", code)

    assert preview.ok is True, preview.validation.errors
    assert preview.new_source == b"export const f = (x: number) => {\n  return { id: x }\n}\n"


def test_crlf_body_edit_keeps_crlf(ts_repo):
    source = MATH_TS.replace(b"\n", b"\r\n")
    ts_repo.root.joinpath("math.ts").write_bytes(source)
    from zhao.indexer import index_repo

    index_repo(ts_repo.root, ts_repo.graph)

    preview = preview_replace_body(ts_repo, "math.ts", "add", "return a + b + c + 1")

    assert preview.ok is True, preview.validation.errors
    expected = source.replace(b"return a + b + c", b"return a + b + c + 1")
    assert preview.new_source == expected
    assert b"\n" not in preview.new_source.replace(b"\r\n", b"")


def test_apply_then_undo_round_trips_math_ts(ts_repo):
    res = apply_replace_body(ts_repo, "math.ts", "add", "return a + b + c + 1")

    assert res.applied is True
    assert res.batch_id
    assert (ts_repo.root / "math.ts").read_bytes() != MATH_TS

    j = open_repo_journal(Path(ts_repo.graph.db.database_path))
    try:
        out = undo_batch(j, ts_repo, res.batch_id)
    finally:
        j.conn.close()

    assert out.ok is True
    assert (ts_repo.root / "math.ts").read_bytes() == MATH_TS


def test_batch_replace_body_matches_single_op(build_indexed):
    batch_ns = build_indexed({"math.ts": MATH_TS})
    single_ns = build_indexed({"math.ts": MATH_TS})
    batch_repo = Repo(graph=batch_ns.g, root=batch_ns.repo)
    single_repo = Repo(graph=single_ns.g, root=single_ns.repo)

    batched = apply_batch(
        batch_repo,
        path="math.ts",
        ops=[{"op": "replace_body", "name_path": "add", "code": "return a + b + c + 1"}],
    )
    single = apply_replace_body(single_repo, "math.ts", "add", "return a + b + c + 1")

    assert batched.applied is True
    assert single.applied is True
    assert (batch_repo.root / "math.ts").read_bytes() == (
        single_repo.root / "math.ts"
    ).read_bytes()