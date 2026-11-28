"""Regression cases for write safety findings in the plugin review."""

from pathlib import Path

import pytest

from m2.conftest import build_indexed_repo, journal_entries  # noqa: F401 (fixtures)
from zhao import journal, rename as rename_lib
from zhao.graph import _rows
from zhao.read import status, uses
from zhao.rename import apply_rename, preview_rename
from zhao.write import apply_batch, preview_batch, preview_delete


@pytest.mark.parametrize(("alias", "call"), [
    ("plus", "plus(add=1)"),
    ("plus", 'plus("add")'),
    ("add_alias", "add_alias(1)"),
])
def test_rename_keeps_non_reference_spelling(build_indexed_repo, alias, call):
    caller = f"from lib import add as {alias}\n\ndef use():\n    return {call}\n"
    repo = build_indexed_repo({"lib.py": b"def add(*args, **kwargs):\n    return 1\n",
                               "caller.py": caller.encode()})
    assert [hit["file"] for hit in uses(repo, "add")] == ["caller.py"]

    result = preview_rename(repo, "lib.py", "add", "sum_args", strict=False)
    assert result.ok
    assert result.new_sources["caller.py"] == caller.replace(
        "import add as", "import sum_args as"
    ).encode()
    assert {site["kind"] for site in result.sites} == {"definition", "import"}
    strict = preview_rename(repo, "lib.py", "add", "sum_args")
    if alias == "plus":
        assert strict.error_code == "scope_uncertain"
        assert len(strict.uncertainty) == 1
    else:
        assert strict.ok


def test_delete_checks_only_resolved_uses_of_exact_definition(build_indexed_repo):
    source = b"def run():\n    return 1\n"
    repo = build_indexed_repo({
        "a.py": source, "b.py": source,
        "caller.py": b"from b import run\n\nresult = run()\n",
    })
    assert [hit["file"] for hit in uses(repo, "run")] == ["caller.py"]
    assert preview_delete(repo, "a.py", "run").ok
    result = preview_delete(repo, "b.py", "run")
    assert result.error_code == "has_callers"
    assert [hit["file"] for hit in result.callers] == ["caller.py"]

    ops = [{"op": "text_edit", "find": "return 1", "replace": "return 100"},
           {"op": "delete", "name_path": "run"}]
    assert preview_batch(repo, "a.py", ops).ok
    assert preview_batch(repo, "b.py", ops).error_code == "has_callers"


def test_delete_reports_resolved_caller_of_duplicated_qualified_name(build_indexed_repo):
    """Bug #49: a resolved cross-module caller must never drop out of the
    has_callers refusal. The reporter's index also held a second symbol row
    for the same qualified name_path, and the caller's USES edge pointed at
    that row; a file-scoped lookup then saw no caller and delete would have
    removed the live definition silently.
    """
    work = (
        b"defmodule MiraiRedux.Work do\n"
        b"  def make_obligation(person, what), do: {person, what}\n"
        b"end\n"
    )
    tools = (
        b"defmodule MiraiRedux.Tools do\n"
        b"  alias MiraiRedux.Work\n"
        b'  def go(), do: Work.make_obligation("a", "b")\n'
        b"end\n"
    )
    repo = build_indexed_repo({
        "lib/mirai_redux/work.ex": work,
        "lib/mirai_redux/tools.ex": tools,
    })
    name = "MiraiRedux.Work/make_obligation/2"
    expected = [("lib/mirai_redux/tools.ex", "MiraiRedux.Tools/go/0")]
    assert [(h["file"], h["in_symbol"]) for h in uses(repo, name)] == expected

    # The stale duplicate: the same qualified name_path on a second row, with
    # the resolved caller re-pointed at it.
    (ref_id,) = _rows(
        repo.graph,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE s.name_path = $n "
        "AND r.file = 'lib/mirai_redux/tools.ex' RETURN r.id",
        {"n": name},
    )[0]
    stale_id = 9_999_999_999
    repo.graph.conn.execute(
        "CREATE (s:Symbol {id: $id, file: $f, name_path: $n, kind: 'function', "
        "start_byte: 0, end_byte: 0, body_start: 0, body_end: 0, "
        "sig_hash: '', body_status: 'ok'})",
        {"id": stale_id, "f": "scratch/work.ex", "n": name},
    )
    repo.graph.conn.execute(
        "MATCH (r:Ref {id: $r})-[e:USES]->() DELETE e", {"r": ref_id}
    )
    repo.graph.conn.execute(
        "MATCH (r:Ref {id: $r}), (s:Symbol {id: $s}) CREATE (r)-[:USES]->(s)",
        {"r": ref_id, "s": stale_id},
    )

    preview = preview_delete(repo, "lib/mirai_redux/work.ex", name)
    resolved = [(h["file"], h["in_symbol"]) for h in uses(repo, name)]
    assert expected[0] in resolved  # the aliased caller is still resolved
    assert preview.error_code == "has_callers"
    assert [(h["file"], h["in_symbol"]) for h in preview.callers] == resolved


def test_delete_keeps_same_named_python_methods_file_scoped(build_indexed_repo):
    source = b"class Box:\n    value = 0\n\n    def run(self):\n        return 1\n"
    repo = build_indexed_repo({
        "a.py": source,
        "b.py": source,
        "caller.py": b"def call(box):\n    return box.run()\n",
    })
    repo.graph.conn.execute(
        "MATCH (r:Ref {file: 'caller.py', target_name: 'box.run'}), "
        "(s:Symbol {file: 'b.py', name_path: 'Box/run'}) CREATE (r)-[:USES]->(s)"
    )

    assert [hit["file"] for hit in uses(repo, "Box/run")] == ["caller.py"]
    assert preview_delete(repo, "a.py", "Box/run").ok
    assert preview_delete(repo, "b.py", "Box/run").error_code == "has_callers"


def test_rename_apply_checks_bytes_inside_the_planned_site(build_indexed_repo, tmp_path, monkeypatch):
    source = b"def add():\n    return 1\n"
    repo = build_indexed_repo({"lib.py": source})
    edited = source.replace(b"add", b"sub")

    def preview_then_external_edit(*args, **kwargs):
        result = preview_rename(*args, **kwargs)
        assert result.ok
        (repo.root / "lib.py").write_bytes(edited)
        return result

    monkeypatch.setattr(rename_lib, "preview_rename", preview_then_external_edit)
    result = apply_rename(repo, "lib.py", "add", "sum_args")
    assert not result.applied
    assert result.error_code == "stale_revision"
    assert (repo.root / "lib.py").read_bytes() == edited
    assert journal_entries(tmp_path) == 0


@pytest.mark.parametrize("late_edit", [False, True])
def test_batch_undo_rolls_back_and_keeps_history(build_indexed_repo, tmp_path, monkeypatch, late_edit):
    sources = {"a.py": b"def add():\n    return 1\n",
               "b.py": b"from a import add\n\nresult = add()\n"}
    repo = build_indexed_repo(sources)
    rename = apply_rename(repo, "a.py", "add", "sum_args")
    assert rename.applied
    post = {name: (repo.root / name).read_bytes() for name in sources}
    late = post["a.py"] + b"# editor changed this after the preflight\n"
    real_write = journal.atomic_write

    def interrupted_write(path, source):
        if not late_edit and path.name == "a.py":
            raise OSError("simulated second restore failure")
        real_write(path, source)
        if late_edit and path.name == "b.py" and source == sources["b.py"]:
            (repo.root / "a.py").write_bytes(late)

    j = journal.open_repo_journal(Path(repo.graph.db.database_path))
    try:
        with monkeypatch.context() as patch:
            patch.setattr(journal, "atomic_write", interrupted_write)
            undo = journal.undo_batch(j, repo, rename.batch_id)
        assert not undo.ok
        assert undo.error_code == ("stale_revision" if late_edit else "write_failed")
        assert (repo.root / "b.py").read_bytes() == post["b.py"]
        assert (repo.root / "a.py").read_bytes() == (late if late_edit else post["a.py"])
        assert status(repo)["stale"] == (["a.py"] if late_edit else [])
        assert journal_entries(tmp_path) == 2

        if late_edit:
            (repo.root / "a.py").write_bytes(post["a.py"])
        assert journal.undo_batch(j, repo, rename.batch_id).ok
        assert {name: (repo.root / name).read_bytes() for name in sources} == sources
        assert journal_entries(tmp_path) == 0
    finally:
        j.conn.close()


def test_empty_batch_refuses_without_writing_or_journaling(build_indexed_repo, tmp_path):
    repo = build_indexed_repo({"a.py": b"value = 1\n"})
    path = repo.root / "a.py"
    before = path.stat()
    preview = preview_batch(repo, "a.py", [])
    applied = apply_batch(repo, "a.py", [])
    assert preview.error_code == applied.error_code == "empty_batch"
    assert not preview.ok and not applied.applied
    assert path.stat().st_ino == before.st_ino
    assert path.read_bytes() == b"value = 1\n"
    assert journal_entries(tmp_path) == 0
