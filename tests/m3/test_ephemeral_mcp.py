"""Issue #98: persisted activated roots across ephemeral MCP stdio calls.

Harnesses such as Antigravity spawn a short-lived ``zhao-mcp`` stdio process per
tool call from a CWD outside the workspace. Persisting activated roots under
``ZHAO_STATE_DIR`` lets subsequent stdio calls re-attach transparently when one
root is persisted, require ``root=`` when several are persisted, and always
accept explicit ``root=<activated repo>`` while keeping HTTP connections
strictly isolated.
"""

from m2.conftest import WRITE_SOURCES
from m3.http_util import (
    activate, connected, connected_http, err, http_server, mk_repo, ok, run,
    stdio_params,
)


def test_ephemeral_stdio_persisted_roots_and_explicit_root(tmp_path):
    """Mirror 6 independent short-lived stdio subprocesses sharing ZHAO_STATE_DIR."""
    repo_a = mk_repo(tmp_path / "repo_a", WRITE_SOURCES).resolve()
    repo_b = mk_repo(tmp_path / "repo_b", WRITE_SOURCES).resolve()
    repo_c = mk_repo(tmp_path / "repo_c", WRITE_SOURCES).resolve()
    state = tmp_path / "state"
    # Use a neutral CWD outside every repo, matching Antigravity's bundle CWD.
    neutral_cwd = tmp_path / "bundle_cwd"
    neutral_cwd.mkdir()
    params = stdio_params(repo_a, state, neutral_cwd)

    async def body():
        # 1. Subprocess 1 activates repo_a and exits.
        async with connected(params) as (s, _):
            act = await activate(s, repo_a)
            assert act["files"] > 0

        # 2. Subprocess 2 calls status() and outline() with no root -> uses repo_a.
        async with connected(params) as (s, _):
            st = await ok(s, "status")
            assert st["repo"] == str(repo_a)
            assert st["files"] > 0
            assert st["roots"] == [str(repo_a)]
            out = await ok(s, "outline", {"path": "arith.py"})
            assert out["file"] == "arith.py"
            assert out["symbols"]

        # 3. Subprocess 3 activates repo_b and exits.
        async with connected(params) as (s, _):
            await activate(s, repo_b)

        # 4. Subprocess 4 omits root -> outline refuses ambiguous_root; status lists roots.
        expected_roots = sorted([str(repo_a), str(repo_b)])
        async with connected(params) as (s, _):
            e = await err(s, "outline", {"path": "arith.py"})
            assert e["code"] == "ambiguous_root"
            assert e["roots"] == expected_roots
            st = await ok(s, "status")
            assert st["repo"] is None
            assert st["roots"] == expected_roots

        # 5. Subprocess 5 passes explicit root=repo_a -> status, outline, replace_body work.
        async with connected(params) as (s, _):
            st = await ok(s, "status", {"root": str(repo_a)})
            assert st["repo"] == str(repo_a)
            assert st["roots"] == expected_roots
            out = await ok(s, "outline", {"path": "arith.py", "root": str(repo_a)})
            assert out["file"] == "arith.py"
            preview = await ok(s, "replace_body", {
                "path": "arith.py", "name_path": "add",
                "code": "return a + b + 1", "root": str(repo_a), "apply": False,
            })
            assert preview["ok"] is True

        # 6. Subprocess 6 passes unactivated root=repo_c -> refuses no_active_repo.
        async with connected(params) as (s, _):
            e1 = await err(s, "outline", {"path": "arith.py", "root": str(repo_c)})
            assert e1["code"] == "no_active_repo"
            e2 = await err(s, "status", {"root": str(repo_c)})
            assert e2["code"] == "no_active_repo"

    run(body())


def test_http_keeps_strict_per_connection_isolation(tmp_path):
    """Persisted stdio roots never auto-attach on unnamed --http calls."""
    repo_a = mk_repo(tmp_path / "repo_a", WRITE_SOURCES).resolve()
    state = tmp_path / "state"
    neutral_cwd = tmp_path / "bundle_cwd"
    neutral_cwd.mkdir()
    params = stdio_params(repo_a, state, neutral_cwd)

    async def body():
        async with connected(params) as (s, _):
            await activate(s, repo_a)

        with http_server(repo_a, state, neutral_cwd) as hs:
            async with connected_http(hs.url) as (s, _):
                e = await err(s, "outline", {"path": "arith.py"})
                assert e["code"] == "no_active_repo"
                st = await ok(s, "status")
                assert st["repo"] is None
                # Explicit root= still works against a persisted warm store.
                out = await ok(s, "outline", {"path": "arith.py", "root": str(repo_a)})
                assert out["file"] == "arith.py"

    run(body())
