"""MCP write-surface conformance — m2-tests.md §4 (replace_body preview/apply,
error taxonomy, undo, reindex / re-activation).

Split from test_mcp_server.py for the repository's <=500-line rule; test
bodies unchanged. Shared helpers live in m2.mcp_util; the mcp_env fixture
in m2.conftest. Red-first: zhao.mcp_server is absent, so the subprocess
exits immediately and the SDK client connection fails — a clean,
timeout-bounded failure, never a hang. Hermetic: ZHAO_STATE_DIR points
at a fresh pytest tmp dir per test; the subprocess is always reaped.
"""

from pathlib import Path

from m2.mcp_util import (
    _bounds,
    _sha,
    _validation_errors,
    activate,
    call,
    connected,
    err,
    ok,
    run,
)


# --- replace_body preview / apply -------------------------------------------


def test_address_reads_report_stale_ranges(mcp_env):
    path = mcp_env.root / "arith.py"

    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            args = {"path": "arith.py", "name_path": "add"}
            original = await ok(session, "inspect", args)
            path.write_bytes(b"# shift the definitions\n" + path.read_bytes())
            # An external edit is reconciled before the next call: reads never
            # serve stale ranges, and no manual reindex is needed (swarm audit).
            live = await ok(session, "inspect", args)
            assert live["revision"] == _sha(path.read_bytes())
            assert live["start_byte"] > original["start_byte"]

    run(body())


def test_replace_preview_no_mutation(mcp_env):
    target = mcp_env.root / "arith.py"
    pre = target.read_bytes()

    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            p = await ok(session, "replace_body", {
                "path": "arith.py", "name_path": "add",
                "code": "return a - b", "apply": False,
            })
            assert set(p) == {"ok", "diff", "bytes_changed", "validation"}
            assert "new_source" not in p  # bytes NOT shipped over MCP
            assert p["ok"] is True
            assert "@@" in p["diff"] and p["bytes_changed"] > 0
            assert p["validation"]["ok"] is True and p["validation"]["errors"] == []
            assert target.read_bytes() == pre  # disk UNCHANGED

    run(body())


def test_replace_apply_mutates(mcp_env):
    target = mcp_env.root / "arith.py"
    pre = target.read_bytes()

    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            p = await ok(session, "replace_body", {
                "path": "arith.py", "name_path": "add",
                "code": "return a - b", "apply": True,
            })
            assert set(p) == {"applied", "path", "new_revision", "batch_id", "diff", "bytes_changed", "validation"}
            assert p["applied"] is True
            assert p["path"] == str(target)
            assert isinstance(p["batch_id"], str) and p["batch_id"]
            assert target.read_bytes() != pre  # disk changed
            assert p["new_revision"] == _sha(target.read_bytes())
            assert p["validation"]["ok"] is True

    run(body())


def test_replace_preview_is_a_promise(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            args = {"path": "arith.py", "name_path": "add", "code": "return a - b"}
            pv = await ok(session, "replace_body", {**args, "apply": False})
            ap = await ok(session, "replace_body", {**args, "apply": True})
            assert ap["diff"] == pv["diff"]
            assert ap["bytes_changed"] == pv["bytes_changed"]
            assert ap["validation"] == pv["validation"]

    run(body())


def test_apply_resolves_new_calls_not_just_splices(mcp_env):
    """Zhao is graph + resolution, not just AST editing: a new call
    created by an applied body edit must gain a RESOLVED uses edge (the
    M1 resolution engine ran, not only the splice), and existing cross-file
    uses must survive the reindex (m1.md §3.4–3.5 invariants)."""
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            assert await ok(session, "uses", {"name_path": "sub"}) == []
            await ok(session, "replace_body", {
                "path": "arith.py", "name_path": "add",
                "code": "return sub(a, b)", "apply": True,
            })
            u = await ok(session, "uses", {"name_path": "sub"})
            assert {(h["file"], h["in_symbol"]) for h in u} == {("arith.py", "add")}
            a = await ok(session, "uses", {"name_path": "add"})
            assert {(h["file"], h["in_symbol"]) for h in a} == {("caller.py", "use_add")}

    run(body())


# --- error taxonomy via MCP -------------------------------------------------


def test_error_unknown_target(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            e = await err(session, "replace_body", {
                "path": "arith.py", "name_path": "does_not_exist", "code": "return 1",
            })
            assert e["code"] == "unknown_target"
            assert isinstance(e["message"], str) and e["message"]

    run(body())


def test_error_ambiguous_target_candidates(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            e = await err(session, "replace_body", {
                "path": "dupe.py", "name_path": "twin", "code": "return 9",
            })
            assert e["code"] == "ambiguous_target"
            cands = e["candidates"]
            assert len(cands) >= 2
            assert all({"path", "name_path", "range"} <= set(c) for c in cands)
            assert all(c["path"] == "dupe.py" and c["name_path"] == "twin" for c in cands)
            assert all(len(c["range"]) == 2 for c in cands)

    run(body())


def test_error_stale_revision_candidates(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            e = await err(session, "replace_body", {
                "path": "arith.py", "name_path": "add",
                "code": "return a - b", "revision": "0" * 64,
            })
            assert e["code"] == "stale_revision"
            cands = e["candidates"]
            assert len(cands) >= 1
            assert cands[0]["path"] == "arith.py" and cands[0]["name_path"] == "add"

    run(body())


def test_error_syntax_rejected_validation_ranges(mcp_env):
    target = mcp_env.root / "arith.py"
    pre = target.read_bytes()

    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            is_error, payload = await call(session, "replace_body", {
                "path": "arith.py", "name_path": "add", "code": "return +",
            })
            assert is_error is True
            assert payload["error"]["code"] == "syntax_rejected"
            errors = _validation_errors(payload)
            assert len(errors) > 0  # error ranges attached
            for r in errors:
                lo, hi = _bounds(r)
                assert isinstance(lo, int) and isinstance(hi, int)
                assert 0 <= lo <= hi
            assert target.read_bytes() == pre  # I5: never apply broken syntax

    run(body())


def test_error_unindexed_file(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            e = await err(session, "replace_body", {
                "path": "not_in_graph.py", "name_path": "x", "code": "return 1",
            })
            assert e["code"] == "unindexed_file"

    run(body())


# --- undo -------------------------------------------------------------------


def test_undo_preview_no_mutation(mcp_env):
    target = mcp_env.root / "arith.py"
    pre = target.read_bytes()

    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            await ok(session, "replace_body", {
                "path": "arith.py", "name_path": "add", "code": "return a - b", "apply": True,
            })
            post = target.read_bytes()
            assert post != pre
            p = await ok(session, "undo", {"path": "arith.py", "apply": False})
            assert set(p) == {"ok", "revision", "error_code", "batch_id"}
            assert p["ok"] is True and p["error_code"] is None
            assert p["revision"] == _sha(pre)  # pre_revision that WOULD be restored
            assert target.read_bytes() == post  # preview did NOT mutate

    run(body())


def test_undo_apply_restores(mcp_env):
    target = mcp_env.root / "arith.py"
    pre = target.read_bytes()

    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            await ok(session, "replace_body", {
                "path": "arith.py", "name_path": "add", "code": "return a - b", "apply": True,
            })
            assert target.read_bytes() != pre
            p = await ok(session, "undo", {"path": "arith.py", "apply": True})
            assert p["ok"] is True
            assert p["revision"] == _sha(pre)
            assert target.read_bytes() == pre  # restored

    run(body())


def test_undo_no_history_error(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)  # no apply ⇒ no journal history
            e = await err(session, "undo", {"path": "arith.py", "apply": False})
            assert e["code"] == "unknown_target"

    run(body())


def test_undo_refuses_changed_since(mcp_env):
    target = mcp_env.root / "arith.py"

    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            await ok(session, "replace_body", {
                "path": "arith.py", "name_path": "add", "code": "return a - b", "apply": True,
            })
            external = target.read_bytes() + b"\n# external edit\n"
            target.write_bytes(external)  # changed since the batch
            e = await err(session, "undo", {"path": "arith.py", "apply": True})
            assert e["code"] == "stale_revision"
            assert target.read_bytes() == external  # undo did not touch it

    run(body())


# --- reindex / re-activation ------------------------------------------------


def test_reindex_clears_stale_and_updates_graph(mcp_env):
    target = mcp_env.root / "arith.py"

    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            assert (await ok(session, "status", {}))["stale"] == []
            assert await ok(session, "where", {"name": "extra"}) == []
            target.write_bytes(target.read_bytes() + b"\ndef extra():\n    return 7\n")
            # reconciled before the call: never stale, the new def is indexed
            assert (await ok(session, "status", {}))["stale"] == []
            rp = await ok(session, "reindex", {})
            assert {"files", "symbols", "refs", "unresolved", "stale"} <= set(rp)
            assert rp["stale"] == []
            w = await ok(session, "where", {"name": "extra"})
            assert len(w) == 1 and w[0]["file"] == "arith.py"  # graph updated
            assert (await ok(session, "status", {}))["stale"] == []

    run(body())


def test_reactivation_closes_handle_and_switches_repo(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            a = await activate(session, mcp_env.root)
            assert a["files"] == 6
            # Re-activate the SAME store: must close the prior handle first
            # (one Ladybug handle per store) — a second live handle corrupts.
            a2 = await activate(session, mcp_env.root)
            assert a2["files"] == 6 and Path(a2["repo"]) == mcp_env.root
            assert len(await ok(session, "where", {"name": "add"})) == 1
            # Switch to a different repo: status follows the new active repo.
            b = await activate(session, mcp_env.root2)
            assert Path(b["repo"]) == mcp_env.root2 and b["files"] == 1
            st = await ok(session, "status", {})
            assert Path(st["repo"]) == mcp_env.root2 and st["files"] == 1

    run(body())
