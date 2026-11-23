"""M3.4 MCP surface extension + recover-at-activate — docs/specs/m3-tests.md §4
rows 5–10 (m3.md §3.2/§3.3/§3.4/§3.6).

The new tools (insert_adjacent, delete, text_edit, apply_batch, rename) are driven
over streamable-HTTP against a fresh hermetic fixture; disk bytes + the undo
journal are the independent ground truth (read-only sqlite, never a second
Ladybug handle). Red-first: nothing binds the HTTP port yet, so these are clean
CONNECTION reds. The recover-at-activate case is driven over STDIO (which works)
so it is a BEHAVIORAL red: activate_repo does not yet run journal.recover, so the
unlanded journal row survives.

Wire-shape decisions (flagged in the tester report, simplest resolutions):
- New-tool success envelopes mirror the frozen replace_body convention
  (preview {ok, diff, bytes_changed, validation}; apply {applied, new_revision,
  batch_id, ...}); rename mirrors its library result fields (sites, uncertainty,
  warnings, new_revisions, batch_id). Bytes (new_source/new_sources) are NOT
  shipped over MCP.
- Refusal attachments live INSIDE the error object as siblings of code/message,
  exactly like the existing ``candidates``: error.callers (has_callers),
  error.occurrences (ambiguous_match), error.uncertainty (scope_uncertain).
- undo batch form is {"batch_id": <id>, "apply": true} (no path); the path form is
  unchanged (frozen m2 tests cover it).
"""

from m1.conftest import _write_proj
from m2.conftest import ARITH_BYTES, WRITE_SOURCES
from glyphon.journal import open_journal, record
from glyphon.state import repo_store_dir
from m3.http_util import (
    activate,
    connected,
    err,
    http_session,
    mk_repo,
    ok,
    run,
    stdio_params,
)
from m3.rename_util import (
    CLEAN_SOURCES,
    GETATTR_SOURCES,
    assert_sites_shape,
    assert_uncertainty_shape,
    journal_rows,
)
from m3.write_ops_util import BATCH_OPS, MUL_CODE, _occurrences, _sha


# --- insert_adjacent (m3-tests §4 row 5) -------------------------------------


def test_insert_adjacent_surface(tmp_path):
    root = mk_repo(tmp_path / "proj", WRITE_SOURCES)
    target = root / "arith.py"
    pre = target.read_bytes()

    async def body():
        async with http_session(root, tmp_path / "state", tmp_path) as s:
            await activate(s, root)
            p = await ok(s, "insert_adjacent", {
                "path": "arith.py", "name_path": "add", "position": "after",
                "code": MUL_CODE, "apply": False})
            assert p["ok"] is True and p["bytes_changed"] > 0
            assert target.read_bytes() == pre  # preview no-mutation
            a = await ok(s, "insert_adjacent", {
                "path": "arith.py", "name_path": "add", "position": "after",
                "code": MUL_CODE, "apply": True})
            assert a["applied"] is True
            assert a["new_revision"] == _sha(target.read_bytes())
            ol = await ok(s, "outline", {"path": "arith.py"})
            assert "mul" in {x["name_path"] for x in ol["symbols"]}  # symbol added
            e = await err(s, "insert_adjacent", {
                "path": "arith.py", "name_path": "sub", "position": "after",
                "code": "def add(a, b):\n    return 0\n", "apply": False})
            assert e["code"] == "collision"  # new def `add` already exists

    run(body())


# --- delete (m3-tests §4 row 6) ----------------------------------------------


def test_delete_surface(tmp_path):
    root = mk_repo(tmp_path / "proj", WRITE_SOURCES)
    arith = root / "arith.py"
    pre = arith.read_bytes()

    async def body():
        async with http_session(root, tmp_path / "state", tmp_path) as s:
            await activate(s, root)
            e = await err(s, "delete", {"path": "arith.py", "name_path": "add", "apply": False})
            assert e["code"] == "has_callers"
            callers = e["callers"]
            assert {(c["file"], c["in_symbol"]) for c in callers} == {("caller.py", "use_add")}
            assert arith.read_bytes() == pre  # no mutation on refusal
            a = await ok(s, "delete", {"path": "arith.py", "name_path": "sub", "apply": True})
            assert a["applied"] is True
            ol = await ok(s, "outline", {"path": "arith.py"})
            assert "sub" not in {x["name_path"] for x in ol["symbols"]}  # removed

    run(body())


# --- text_edit (m3-tests §4 row 7) -------------------------------------------


def test_text_edit_surface(tmp_path):
    root = mk_repo(tmp_path / "proj", WRITE_SOURCES)
    arith = root / "arith.py"
    pre = arith.read_bytes()

    async def body():
        async with http_session(root, tmp_path / "state", tmp_path) as s:
            await activate(s, root)
            e = await err(s, "text_edit", {
                "path": "arith.py", "find": "return a", "replace": "return a", "apply": False})
            assert e["code"] == "ambiguous_match"
            occ = e["occurrences"]
            assert occ == _occurrences(pre, b"return a")  # independent offsets
            assert len(occ) >= 2 and occ == sorted(occ)
            assert arith.read_bytes() == pre
            a = await ok(s, "text_edit", {
                "path": "arith.py", "find": "return a + b",
                "replace": "return a - b", "apply": True})
            assert a["applied"] is True
            assert b"return a - b" in arith.read_bytes()

    run(body())


# --- apply_batch (m3-tests §4 row 8) -----------------------------------------


def test_apply_batch_one_journal_entry(tmp_path):
    root = mk_repo(tmp_path / "proj", WRITE_SOURCES)
    arith = root / "arith.py"
    pre = arith.read_bytes()
    state = tmp_path / "state"

    async def body():
        async with http_session(root, state, tmp_path) as s:
            await activate(s, root)
            a = await ok(s, "apply_batch", {"path": "arith.py", "ops": BATCH_OPS, "apply": True})
            assert a["applied"] is True
            assert arith.read_bytes() != pre

    run(body())
    rows = journal_rows(state)
    assert len(rows) == 1  # ONE journal entry (batch pre-image)
    assert rows[0]["path"] == "arith.py"


def test_apply_batch_any_op_refusal_zero_mutation(tmp_path):
    root = mk_repo(tmp_path / "proj", WRITE_SOURCES)
    arith = root / "arith.py"
    pre = arith.read_bytes()
    state = tmp_path / "state"

    async def body():
        async with http_session(root, state, tmp_path) as s:
            await activate(s, root)
            ops = [
                {"op": "replace_body", "name_path": "add", "code": "return 1"},
                {"op": "replace_body", "name_path": "nope", "code": "return 2"},
            ]
            e = await err(s, "apply_batch", {"path": "arith.py", "ops": ops, "apply": True})
            assert e["code"] == "unknown_target"  # first refusing op's code surfaces
            assert arith.read_bytes() == pre  # ZERO mutation

    run(body())
    assert journal_rows(state) == []  # no journal entry on refusal


# --- rename (m3-tests §4 row 9) ----------------------------------------------


def test_rename_preview_sites_uncertainty_shape(tmp_path):
    root = mk_repo(tmp_path / "proj", GETATTR_SOURCES)

    async def body():
        async with http_session(root, tmp_path / "state", tmp_path) as s:
            await activate(s, root)
            # strict=false ⇒ successful preview carrying sites AND uncertainty
            p = await ok(s, "rename", {
                "path": "arith.py", "name_path": "add", "new_name": "triple",
                "strict": False, "apply": False})
            assert p["ok"] is True
            assert_sites_shape(p["sites"], GETATTR_SOURCES, "add")
            assert_uncertainty_shape(p["uncertainty"], GETATTR_SOURCES, "add")

    run(body())


def test_rename_strict_scope_uncertain_envelope(tmp_path):
    root = mk_repo(tmp_path / "proj", GETATTR_SOURCES)
    pre = {f: (root / f).read_bytes() for f in GETATTR_SOURCES}

    async def body():
        async with http_session(root, tmp_path / "state", tmp_path) as s:
            await activate(s, root)
            e = await err(s, "rename", {
                "path": "arith.py", "name_path": "add", "new_name": "triple", "apply": False})
            assert e["code"] == "scope_uncertain"  # strict is the DEFAULT
            assert_uncertainty_shape(e["uncertainty"], GETATTR_SOURCES, "add")
            assert {f: (root / f).read_bytes() for f in GETATTR_SOURCES} == pre

    run(body())


def test_rename_apply_updates_callers_undo_batch_restores_all(tmp_path):
    root = mk_repo(tmp_path / "proj", CLEAN_SOURCES)
    pre = {f: (root / f).read_bytes() for f in CLEAN_SOURCES}

    async def body():
        async with http_session(root, tmp_path / "state", tmp_path) as s:
            await activate(s, root)
            a = await ok(s, "rename", {
                "path": "arith.py", "name_path": "add", "new_name": "triple", "apply": True})
            assert a["applied"] is True
            bid = a["batch_id"]
            assert isinstance(bid, str) and bid
            u_new = await ok(s, "uses", {"name_path": "triple"})
            assert {(h["file"], h["in_symbol"]) for h in u_new} == {("caller.py", "use_add")}
            assert await ok(s, "uses", {"name_path": "add"}) == []  # old name gone
            assert (root / "arith.py").read_bytes() != pre["arith.py"]
            assert (root / "caller.py").read_bytes() != pre["caller.py"]
            # undo {batch_id, apply:true} restores ALL files of the batch
            u = await ok(s, "undo", {"batch_id": bid, "apply": True})
            assert u["ok"] is True
            assert (root / "arith.py").read_bytes() == pre["arith.py"]
            assert (root / "caller.py").read_bytes() == pre["caller.py"]

    run(body())


# --- recover at activate (m3-tests §4 row 10; m3.md §3.6) --------------------


def test_recover_at_activate_clears_unlanded_row(tmp_path):
    """Crash state: a journal row whose write never landed (disk at pre-image).
    activate_repo must run journal.recover and DELETE the unmatched row.

    Driven over STDIO (the working transport) so this is a BEHAVIORAL red while
    recover is unwired: the row survives activation. The crash state is built
    with library journal.record (sqlite only — never a second Ladybug handle).
    """
    root = tmp_path / "proj"
    _write_proj(root, {"arith.py": ARITH_BYTES})
    state = tmp_path / "state"
    store_dir = repo_store_dir(root, state).parent
    j = open_journal(store_dir)
    pre_image = (root / "arith.py").read_bytes()
    post_image = pre_image.replace(b"return a + b", b"return a - b")  # never landed
    record(j, "crashbatch", "arith.py", pre_image, _sha(pre_image), _sha(post_image))
    j.conn.close()
    assert (root / "arith.py").read_bytes() == pre_image  # disk at pre-image
    assert len(journal_rows(state)) == 1

    params = stdio_params(root, state, tmp_path)

    async def body():
        async with connected(params) as (s, _):
            await activate(s, root)

    run(body())
    assert journal_rows(state) == []  # recover cleared the unlanded row
