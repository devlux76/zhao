"""Swarm safety: many HTTP sessions editing ONE repo at the same time.

The SDK runs each sync tool call in its own worker thread, so concurrent
sessions reach the same shared repo handle in parallel. Every tool call is
serialized per repo root (mcp_session.call_lock), so:

* no lost updates: N agents each change their own line of the SAME file, and
  every change is present at the end;
* revision-gated edits never clobber: a stale revision is refused with
  ``stale_revision`` and the agent re-reads and retries;
* the index stays consistent with disk (no stale files) and every applied edit
  is journaled, so undo walks them back cleanly.
"""

import asyncio

from m3.http_util import call, connected_http, http_server, mk_repo, ok

AGENTS = 12
FILE = "swarm.py"
SOURCES = {
    FILE: "".join(f"def f{i}():\n    return 0  # <m{i}>\n\n\n" for i in range(AGENTS)).encode(),
}


async def _agent(url: str, root, i: int, use_revision: bool) -> tuple[int, str]:
    """One agent: activate, then change only its own marker line.
    Returns (tries, batch_id of the landed edit)."""
    find = f"return 0  # <m{i}>"
    replace = f"return {i + 1}  # <m{i}>"
    async with connected_http(url) as (s, _):
        await ok(s, "activate_repo", {"path": str(root)})
        for attempt in range(1, 200):
            args = {"path": FILE, "find": find, "replace": replace, "apply": True}
            if use_revision:
                is_error, payload = await call(s, "outline", {"path": FILE})
                if is_error:  # a real agent re-reads on stale_revision
                    assert payload["error"]["code"] == "stale_revision", payload
                    continue
                args["revision"] = payload["revision"]
            is_error, payload = await call(s, "text_edit", args)
            if not is_error:
                return attempt, payload["batch_id"]
            code = payload["error"]["code"]
            assert code == "stale_revision", f"agent {i}: unexpected refusal {payload}"
            await asyncio.sleep(0)
        raise AssertionError(f"agent {i} never landed its edit")


def test_concurrent_sessions_never_lose_updates(tmp_path):
    root = mk_repo(tmp_path / "proj", SOURCES)

    async def body():
        with http_server(root, tmp_path / "state", tmp_path) as hs:
            landed = await asyncio.gather(
                *(_agent(hs.url, root, i, use_revision=i % 2 == 0) for i in range(AGENTS))
            )
            assert all(t >= 1 for t, _bid in landed)
            text = (root / FILE).read_text()
            for i in range(AGENTS):
                assert f"return {i + 1}  # <m{i}>" in text, f"lost update for agent {i}"
                assert f"return 0  # <m{i}>" not in text

            async with connected_http(hs.url) as (s, _):
                await ok(s, "activate_repo", {"path": str(root)})
                st = await ok(s, "status", {})
                assert st["stale"] == [], st
                diag = await ok(s, "diagnostics", {"path": FILE})
                assert not diag.get("errors"), diag
                # undo {path} never reverts ANOTHER session's edit (#158).
                is_error, payload = await call(s, "undo", {"path": FILE, "apply": True})
                assert is_error and payload["error"]["code"] == "not_owner", payload
                # Every applied edit was journaled: undo each by batch_id. Only the
                # newest can restore cleanly; the others refuse stale_revision.
                pending = [bid for _t, bid in landed]
                while pending:
                    for bid in list(pending):
                        is_error, payload = await call(s, "undo", {"batch_id": bid, "apply": True})
                        if not is_error:
                            pending.remove(bid)
                            break
                        assert payload["error"]["code"] == "stale_revision", payload
                    else:
                        raise AssertionError(f"no batch could be undone: {pending}")
                assert (root / FILE).read_bytes() == SOURCES[FILE]
                assert (await ok(s, "status", {}))["stale"] == []

    asyncio.run(asyncio.wait_for(body(), 120))
