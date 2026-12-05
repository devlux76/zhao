"""Tests for the v2 MCP server, session registry (#98) and CLI (#94)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, TextContent

from tests.core.test_rename import RenameDemoPack
from tests.core.test_tx_and_checks import TxDemoPack
from zhao import (
    checks, cli, embed_worker, embedder, journal, mcp_server, mcp_session, nav, plugins, store,
)
from zhao.plugins import PackError, PackRegistry

TOOLS = {
    "activate_repo", "status", "outline", "inspect", "where", "uses", "impact", "search",
    "diagnostics", "check", "reindex", "create_file", "replace_body", "insert_adjacent",
    "delete", "text_edit", "apply_batch", "rename", "undo",
    "begin_transaction", "transaction_status", "commit_transaction", "abort_transaction",
    "embedding_status", "trail",
}
S = mcp_server


class Ctx:
    """Stand-in for a live connection (``session._connection.state`` + exit stack)."""

    def __init__(self) -> None:
        self.session = SimpleNamespace(
            _connection=SimpleNamespace(state={}, exit_stack=contextlib.ExitStack())
        )

    def close(self) -> None:
        self.session._connection.exit_stack.close()


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))
    plugins.reset_registry(PackRegistry(packs={}))
    mcp_session.set_transport_mode(http=False)
    yield
    for key in list(mcp_session._shared):
        mcp_session._shared[key].refs = 1
        mcp_session._release(key)
    mcp_session._GLOBAL_STATE.clear()
    mcp_session.set_transport_mode(http=False)
    plugins.reset_registry(None)


@pytest.fixture
def ctxs():
    made: list[Ctx] = []

    def make() -> Ctx:
        made.append(Ctx())
        return made[-1]

    yield make
    for c in made:
        c.close()


def wire(res: CallToolResult) -> tuple[bool, Any]:
    assert isinstance(res.content[0], TextContent)
    return bool(res.is_error), json.loads(res.content[0].text)


def ok(res: CallToolResult) -> Any:
    err, body = wire(res)
    assert not err, body
    return body


def refused(res: CallToolResult, code: str) -> dict[str, Any]:
    err, body = wire(res)
    assert err and body["error"]["code"] == code, body
    return body


def mkrepo(tmp_path: Path, name: str, files: dict[str, str]) -> Path:
    root = tmp_path / name
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    root.mkdir(exist_ok=True)
    return root


# --- CLI ----------------------------------------------------------------------


def test_cli_packs_list_zero_packs(capsys):
    assert cli.main(["packs", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"packs": [], "pack_errors": []}
    assert cli.main(["packs", "list"]) == 0
    assert "No language packs installed." in capsys.readouterr().out


def test_cli_packs_list_with_pack_and_errors(capsys):
    plugins.reset_registry(PackRegistry(
        packs={"txdemo": TxDemoPack()},
        errors=(PackError("load_failed", "bad", "bad:pack", "boom"),),
    ))
    assert cli.main(["packs", "list", "--json"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert set(body["packs"][0]) >= {"language_id", "display_name", "pack_version", "extensions"}
    assert body["pack_errors"][0]["code"] == "load_failed"
    assert cli.main(["packs", "list"]) == 0
    out = capsys.readouterr().out
    assert "txdemo" in out and "bad [load_failed]: boom" in out


def test_cli_images_refresh(monkeypatch, capsys):
    assert cli.main(["images", "refresh"]) == 0
    cap = capsys.readouterr()
    assert "No active language packs" in cap.out and cap.err == ""
    monkeypatch.setattr(checks, "refresh_images", lambda: [checks.ImageRefresh("img:1", None, "sha256:1")])
    assert cli.main(["images", "refresh"]) == 0
    assert "img:1  (absent) -> sha256:1" in capsys.readouterr().out

    def boom():
        raise checks.DockerError("daemon down")

    monkeypatch.setattr(checks, "refresh_images", boom)
    assert cli.main(["images", "refresh"]) == 1
    assert "daemon down" in capsys.readouterr().err


# --- zero-pack MCP surface ------------------------------------------------------


def test_cold_boot_status_and_tool_inventory(ctxs):
    body = ok(S.status(ctxs()))
    assert body["surface"] == 2 and body["repo"] is None and body["roots"] == []
    assert body["packs"] == [] and body["pack_errors"] == [] and body["files"] == 0
    assert {t.name for t in asyncio.run(S.server.list_tools())} == TOOLS


def test_embedding_status_is_unconfigured_without_embed_url(tmp_path, ctxs, monkeypatch):
    monkeypatch.delenv("ZHAO_EMBED_URL", raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("hello\n")
    c = ctxs()
    ok(S.activate_repo(c, str(root)))

    body = ok(S.embedding_status(c))

    assert body["configured"] is False
    assert set(body["counts"]) == {"total", "embedded", "current"}
    assert "worker" not in body


def test_embedding_status_probes_health_without_holding_the_read_view(tmp_path, ctxs):
    """embedding_status reports the contract probe, healthy or broken (Q8)."""
    root = mkrepo(tmp_path, "r", {"a.txt": "x\n"})
    c = ctxs()
    ok(S.activate_repo(c, str(root)))
    repo = mcp_session._shared[str(root.resolve())].repo

    class FakeClient:
        url = "http://embed"
        model = "m"

        def __init__(self, healthy: bool) -> None:
            self.healthy = healthy

        def check(self) -> dict[str, object]:
            if not self.healthy:
                raise embedder.EmbeddingError("contract", "bad dims")
            return {
                "url": self.url, "model": self.model, "contract": embedder.CONTRACT,
                "dims": embedder.DIMS,
            }

    class FakeEmbed:
        def __init__(self, client: FakeClient) -> None:
            self.client = client

        def state(self) -> dict[str, object]:
            return {"running": False}

        def close(self) -> None:
            pass

    repo.embed = FakeEmbed(FakeClient(True))  # type: ignore[assignment]
    try:
        healthy = ok(S.embedding_status(c))
        assert healthy["health"] == {
            "ok": True, "url": "http://embed", "model": "m",
            "contract": embedder.CONTRACT, "dims": embedder.DIMS,
        }

        repo.embed = FakeEmbed(FakeClient(False))  # type: ignore[assignment]
        broken = ok(S.embedding_status(c))
        assert broken["health"] == {"ok": False, "code": "contract", "message": "bad dims"}
    finally:
        repo.embed = None


def test_status_reports_embedding_counts(tmp_path, ctxs, monkeypatch):
    monkeypatch.delenv("ZHAO_EMBED_URL", raising=False)
    plugins.reset_registry(PackRegistry(packs={"txdemo": TxDemoPack()}))
    root = mkrepo(tmp_path, "repo", {"a.demo": "def f():\n    return 1\n"})
    c = ctxs()
    ok(S.activate_repo(c, str(root)))

    body = ok(S.status(c))

    assert body["embeddings"] == {"total": 1, "embedded": 0}


def test_activation_attaches_a_worker_when_an_endpoint_is_configured(tmp_path, ctxs, monkeypatch):
    """Fresh activation and reattach share one embedder-attachment path (Q12)."""
    root = mkrepo(tmp_path, "repo", {"a.txt": "x\n"})

    class FakeClient:
        url = "http://embed"
        model = "m"

        def documents(self, items: list[tuple[str, str]]) -> list[list[float]]:
            return []

        def check(self) -> dict[str, object]:
            return {
                "url": self.url, "model": self.model, "contract": embedder.CONTRACT,
                "dims": embedder.DIMS,
            }

    monkeypatch.setattr(embedder, "from_env", lambda: FakeClient())
    c = ctxs()
    ok(S.activate_repo(c, str(root)))

    repo = mcp_session._shared[str(root.resolve())].repo
    assert repo.embed is not None
    assert ok(S.embedding_status(c))["configured"] is True


def test_trail_tool_is_names_only_without_embedder(tmp_path, ctxs, monkeypatch):
    monkeypatch.delenv("ZHAO_EMBED_URL", raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("def parse_header(data):\n    return data\n")
    c = ctxs()
    ok(S.activate_repo(c, str(root)))

    body = ok(S.trail(c, "parse_header"))

    assert {"trail", "items", "seeds", "embedded", "mode"} <= set(body)
    assert body["mode"] == "names-only"


def test_trail_resolves_the_query_before_the_read_view(tmp_path, ctxs):
    """The embedder round-trip must not hold a reader connection or read slot (Q7)."""
    repo_root = mkrepo(tmp_path, "r", {"a.txt": "x\n"})
    c = ctxs()
    ok(S.activate_repo(c, str(repo_root)))
    repo = mcp_session._shared[str(repo_root.resolve())].repo
    seen: list[object] = []

    class FakeClient:
        def query(self, text: str) -> list[float]:
            seen.append(store.current_snapshot(repo.store))
            return [1.0] + [0.0] * (embedder.DIMS - 1)

    class FakeEmbed:
        client = FakeClient()

        def close(self) -> None:
            pass

    repo.embed = FakeEmbed()  # type: ignore[assignment]
    try:
        assert ok(S.trail(c, "x"))["mode"] == "hybrid"
    finally:
        repo.embed = None
    assert seen == [None]


def test_activate_zero_packs_git_and_non_git(tmp_path, ctxs):
    plain = mkrepo(tmp_path, "plain", {"a.py": "x = 1\n", "n.md": "hi\n", "c.toml": "k = 1\n"})
    body = ok(S.activate_repo(ctxs(), str(plain / ".." / "plain")))
    assert body["repo"] == str(plain.resolve()) and body["files"] == 0 and body["symbols"] == 0
    assert body["packs"] == [] and body["pack_errors"] == []
    gitrepo = mkrepo(tmp_path, "g", {"a.txt": "x\n"})
    subprocess.run(["git", "init", "-q", str(gitrepo)], check=True)
    assert ok(S.activate_repo(ctxs(), str(gitrepo)))["repo"] == str(gitrepo.resolve())


def test_path_containment(tmp_path, ctxs):
    repo = mkrepo(tmp_path, "r", {"a.txt": "x\n"})
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n")
    (repo / "link.txt").symlink_to(outside)
    c = ctxs()
    ok(S.activate_repo(c, str(repo)))
    for p in ("../outside.txt", "link.txt"):
        refused(S.outline(c, p), "outside_active_root")
        refused(S.inspect(c, p), "outside_active_root")
        refused(S.diagnostics(c, p), "outside_active_root")
        refused(S.text_edit(c, p, "secret", "x", apply=True), "outside_active_root")
        refused(S.create_file(c, p, "x", overwrite=True, apply=True), "outside_active_root")
        refused(S.undo(c, p, apply=True), "outside_active_root")
    assert outside.read_text() == "secret\n"


def test_undo_batch_refuses_escaping_symlink_before_reading(tmp_path, ctxs, monkeypatch):
    repo = mkrepo(tmp_path, "r", {"a.txt": "a\n", "b.txt": "b\n"})
    c = ctxs()
    ok(S.activate_repo(c, str(repo)))
    res = ok(S.apply_batch(c, [
        {"op": "text_edit", "path": "a.txt", "find": "a", "replace": "A"},
        {"op": "text_edit", "path": "b.txt", "find": "b", "replace": "B"},
    ], apply=True))

    # After journaling, one target becomes a symlink that escapes the root.
    outside = tmp_path / "outside.txt"
    outside.write_text("external\n")
    (repo / "a.txt").unlink()
    (repo / "a.txt").symlink_to(outside)

    def no_read(target):
        raise AssertionError(f"undo read a journal target before containment: {target}")

    monkeypatch.setattr(journal, "_read_image", no_read)
    # Preview and apply both refuse from journal metadata alone: no peek/undo
    # may touch the journal-listed paths before every one is validated.
    refused(S.undo(c, batch_id=res["batch_id"]), "outside_active_root")
    refused(S.undo(c, batch_id=res["batch_id"], apply=True), "outside_active_root")
    assert outside.read_text() == "external\n"


def test_zero_pack_create_text_edit_undo_and_batch(tmp_path, ctxs):
    repo = mkrepo(tmp_path, "r", {"cfg.toml": 'mode = "alpha"\n', "b.txt": "b\n"})
    c = ctxs()
    ok(S.activate_repo(c, str(repo)))
    assert ok(S.create_file(c, "n.txt", "hi\n"))["applied"] is False and not (repo / "n.txt").exists()
    ok(S.create_file(c, "n.txt", "hi\n", apply=True))
    refused(S.create_file(c, "n.txt", "again\n", apply=True), "already_exists")
    assert ok(S.undo(c, path="n.txt"))["created"] is True and (repo / "n.txt").exists()
    ok(S.undo(c, path="n.txt", apply=True))
    assert not (repo / "n.txt").exists()

    prev = ok(S.text_edit(c, "cfg.toml", "alpha", "beta"))
    rev = prev["revision"]
    assert (repo / "cfg.toml").read_text() == 'mode = "alpha"\n'
    ok(S.text_edit(c, "cfg.toml", "alpha", "beta", revision=rev, apply=True))
    assert (repo / "cfg.toml").read_text() == 'mode = "beta"\n'
    ok(S.undo(c, path="cfg.toml", apply=True))
    assert (repo / "cfg.toml").read_text() == 'mode = "alpha"\n'
    (repo / "cfg.toml").write_text("external\n")
    refused(S.text_edit(c, "cfg.toml", "alpha", "g", revision=rev, apply=True), "stale_revision")
    refused(S.text_edit(c, "missing.txt", "a", "b"), "missing_file")

    edits = [
        {"op": "text_edit", "path": "cfg.toml", "find": "external", "replace": "one"},
        {"op": "text_edit", "path": "b.txt", "find": "b", "replace": "two"},
    ]
    res = ok(S.apply_batch(c, edits, apply=True))
    assert (repo / "cfg.toml").read_text() == "one\n" and (repo / "b.txt").read_text() == "two\n"
    ok(S.undo(c, batch_id=res["batch_id"], apply=True))
    assert (repo / "cfg.toml").read_text() == "external\n" and (repo / "b.txt").read_text() == "b\n"
    bad = [edits[0], {"op": "text_edit", "path": "b.txt", "find": "nope", "replace": "x"}]
    assert wire(S.apply_batch(c, bad, apply=True))[0] is True
    assert (repo / "cfg.toml").read_text() == "external\n"


def test_zero_pack_unsupported_language(tmp_path, ctxs):
    repo = mkrepo(tmp_path, "r", {"app.py": "def f():\n    pass\n"})
    c = ctxs()
    ok(S.activate_repo(c, str(repo)))
    calls = [
        S.outline(c, "app.py"), S.inspect(c, "app.py"), S.diagnostics(c, "app.py"),
        S.replace_body(c, "app.py", "f", "return 1"),
        S.insert_adjacent(c, "app.py", "f", "after", "x"),
        S.delete(c, "app.py", "f"), S.rename(c, "app.py", "f", "g"),
    ]
    for res in calls:
        body = refused(res, "unsupported_language")
        assert ".py" in json.dumps(body)


def test_store_locked_detail_and_corrupt_rebuild(tmp_path, ctxs, monkeypatch):
    repo = mkrepo(tmp_path, "r", {"a.txt": "x\n"})
    sp = nav.store_path_for(repo.resolve(), tmp_path / "state")
    sp.parent.mkdir(parents=True)
    sp.write_bytes(b"not a database" * 100)
    body = ok(S.activate_repo(ctxs(), str(repo)))
    assert "rebuilt" in body

    def locked(*a, **k):
        raise store.StoreLockedError("lock held by pid 999 at /tmp/x.lock", 5.0)

    other = mkrepo(tmp_path, "o", {"a.txt": "x\n"})
    monkeypatch.setattr(store, "open_store", locked)
    err = refused(S.activate_repo(ctxs(), str(other)), "store_locked")["error"]
    assert "pid 999" in err["message"] and "pid 999" in err["detail"]


# --- persisted roots (#98) ---------------------------------------------------------


def test_persisted_root_reattach_stdio_and_http(tmp_path, ctxs):
    a = mkrepo(tmp_path, "a", {"n.txt": "alpha\n"})
    b = mkrepo(tmp_path, "b", {"n.txt": "beta\n"})
    c_dir = mkrepo(tmp_path, "c", {"n.txt": "gamma\n"})
    ca = ctxs()
    ok(S.activate_repo(ca, str(a)))
    roots_file = tmp_path / "state" / "activated_roots.json"
    assert json.loads(roots_file.read_text())["roots"] == [str(a.resolve())]
    ca.close()

    fresh = ctxs()
    assert ok(S.status(fresh))["repo"] == str(a.resolve())
    assert ok(S.text_edit(ctxs(), "n.txt", "alpha", "x"))["applied"] is False
    ok(S.activate_repo(ctxs(), str(b)))
    amb = ctxs()
    both = sorted([str(a.resolve()), str(b.resolve())])
    assert refused(S.text_edit(amb, "n.txt", "alpha", "x"), "ambiguous_root")["error"]["roots"] == both
    assert ok(S.status(amb))["roots"] == both
    assert ok(S.text_edit(amb, "n.txt", "alpha", "x", root=str(a)))["ok"] is True
    refused(S.text_edit(amb, "n.txt", "gamma", "x", root=str(c_dir)), "no_active_repo")

    mcp_session.set_transport_mode(http=True)
    h = ctxs()
    assert ok(S.status(h))["repo"] is None
    refused(S.text_edit(h, "n.txt", "alpha", "x"), "no_active_repo")
    assert ok(S.text_edit(h, "n.txt", "alpha", "x", root=str(a)))["ok"] is True


def test_reattach_attaches_the_embed_worker(tmp_path, ctxs, monkeypatch):
    """A warm-open on a fresh connection must start the worker like a fresh activation (Q4)."""
    a = mkrepo(tmp_path, "a", {"n.txt": "x\n"})
    first = ctxs()
    ok(S.activate_repo(first, str(a)))
    first.close()

    made: list[Any] = []

    class FakeWorker:
        def __init__(self, s, root, client):
            self.pokes = 0
            made.append(self)

        def poke(self) -> None:
            self.pokes += 1

        def close(self) -> None:
            pass

    monkeypatch.setattr(embedder, "from_env", lambda: object())
    monkeypatch.setattr(embed_worker, "EmbedWorker", FakeWorker)

    fresh = ctxs()
    assert ok(S.status(fresh))["repo"] == str(a.resolve())
    entry = mcp_session._shared[str(a.resolve())]
    assert isinstance(entry.repo.embed, FakeWorker)
    assert entry.repo.embed.pokes == 1
    assert len(made) == 1


def test_stale_persisted_root_pruned(tmp_path, ctxs):
    a = mkrepo(tmp_path, "a", {"n.txt": "x\n"})
    c = ctxs()
    ok(S.activate_repo(c, str(a)))
    c.close()
    a.rename(tmp_path / "moved")
    assert mcp_session._persisted_roots(tmp_path / "state") == []
    b = mkrepo(tmp_path, "b", {"n.txt": "x\n"})
    ok(S.activate_repo(ctxs(), str(b)))
    data = json.loads((tmp_path / "state" / "activated_roots.json").read_text())
    assert data["roots"] == [str(b.resolve())]


def test_refcounted_shared_handle(tmp_path):
    a = mkrepo(tmp_path, "a", {"n.txt": "x\n"})
    c1, c2 = Ctx(), Ctx()
    ok(S.activate_repo(c1, str(a)))
    ok(S.activate_repo(c2, str(a)))
    entry = mcp_session._shared[str(a.resolve())]
    assert entry.refs == 2
    c1.close()
    assert entry.refs == 1 and str(a.resolve()) in mcp_session._shared
    c2.close()
    assert str(a.resolve()) not in mcp_session._shared

def test_release_closes_outside_registry_lock(tmp_path, monkeypatch):
    a = mkrepo(tmp_path, "a", {"n.txt": "x\n"})
    c = Ctx()
    ok(S.activate_repo(c, str(a)))
    observed: list[bool] = []
    real_close = nav.Repo.close

    def probe(self):
        observed.append(mcp_session._LOCK._is_owned())
        return real_close(self)

    monkeypatch.setattr(nav.Repo, "close", probe)
    c.close()
    assert observed == [False]
    assert str(a.resolve()) not in mcp_session._shared


# --- all tools with synthetic packs ------------------------------------------------


def test_all_tools_with_synthetic_packs(tmp_path, ctxs, monkeypatch):
    plugins.reset_registry(PackRegistry(packs={"txdemo": TxDemoPack(), "rdemo": RenameDemoPack()}))
    repo = mkrepo(tmp_path, "r", {
        "a.demo": "def foo():\n    return 1\n\ndef bar():\n    call(foo)\n\ndef lone():\n    return 3\n",
        "arith.rpack": "def add(): return 1\n",
        "caller.rpack": "import arith: add\ndef run(): call(add)\n",
    })
    c = ctxs()
    assert ok(S.activate_repo(c, str(repo)))["symbols"] > 0
    assert "txdemo" in {p["language_id"] for p in ok(S.status(c))["packs"]}
    assert ok(S.outline(c, "a.demo"))["symbols"]
    full = ok(S.inspect(c, "a.demo", "foo"))
    assert "body" in full and "source" in full
    slim = ok(S.inspect(c, "a.demo", "foo", include_source=False, include_body=False))
    assert "body" not in slim and "source" not in slim
    assert ok(S.where(c, "foo"))
    assert ok(S.uses(c, "foo"))
    assert ok(S.impact(c, "foo"))
    assert ok(S.search(c, "foo"))
    assert "parse_errors" in ok(S.diagnostics(c, "a.demo"))
    monkeypatch.setattr(checks, "check_repo", lambda p, f=None: checks.CheckResult(ok=True))
    assert ok(S.check(str(repo)))["ok"] is True
    assert ok(S.reindex(c))["files"] >= 3

    rev = ok(S.replace_body(c, "a.demo", "foo", "return 2"))
    assert rev["applied"] is False
    ok(S.replace_body(c, "a.demo", "foo", "return 2", apply=True))
    ok(S.replace_body(c, "a.demo", "foo", "def foo():\n    return 4", include_signature=True, apply=True))
    for pos in ("before", "after", "first_in_body", "last_in_body"):
        code = f"def n_{pos}():\n    return 0" if pos in ("before", "after") else "z = 1"
        ok(S.insert_adjacent(c, "a.demo", "lone", pos, code, apply=True))
    refused(S.delete(c, "a.demo", "foo"), "has_callers")
    ok(S.delete(c, "a.demo", "foo", force=True, apply=True))
    assert "def foo" not in (repo / "a.demo").read_text()

    prev = ok(S.rename(c, "arith.rpack", "add", "plus"))
    assert prev["ok"] and "def add" in (repo / "arith.rpack").read_text()
    res = ok(S.rename(c, "arith.rpack", "add", "plus", apply=True))
    assert "def plus" in (repo / "arith.rpack").read_text()
    ok(S.undo(c, batch_id=res["batch_id"], apply=True))
    assert "def add" in (repo / "arith.rpack").read_text()


# --- live transports ------------------------------------------------------------------


def _env(tmp_path: Path) -> dict[str, str]:
    return {**os.environ, "ZHAO_STATE_DIR": str(tmp_path / "state"), "PYTHONPATH": str(Path(__file__).parents[2] / "src")}


async def _call(params: StdioServerParameters, tool: str, args: dict[str, Any]) -> tuple[bool, Any]:
    async with stdio_client(params) as (r, w), ClientSession(r, w) as sess:
        await sess.initialize()
        return wire(await sess.call_tool(tool, args))


def test_ephemeral_stdio_subprocesses_reattach(tmp_path):
    a = mkrepo(tmp_path, "a", {"n.txt": "alpha\n"})
    b = mkrepo(tmp_path, "b", {"n.txt": "alpha\n"})
    c = mkrepo(tmp_path, "c", {"n.txt": "alpha\n"})
    neutral = tmp_path / "neutral"
    neutral.mkdir()
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "zhao.mcp_server"], env=_env(tmp_path), cwd=str(neutral)
    )

    def call(tool: str, **args: Any) -> tuple[bool, Any]:
        return asyncio.run(_call(params, tool, args))

    edit = {"path": "n.txt", "find": "alpha", "replace": "x"}
    assert call("activate_repo", path=str(a))[0] is False
    assert call("text_edit", **edit)[0] is False
    assert call("activate_repo", path=str(b))[0] is False
    err, body = call("text_edit", **edit)
    assert err and body["error"]["code"] == "ambiguous_root"
    assert body["error"]["roots"] == sorted([str(a.resolve()), str(b.resolve())])
    assert call("text_edit", root=str(a), **edit)[0] is False
    err, body = call("text_edit", root=str(c), **edit)
    assert err and body["error"]["code"] == "no_active_repo"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _http_pair(url: str, repo_a: Path, repo_b: Path) -> list[Any]:
    async def client(root: Path, other: bool) -> list[Any]:
        async with streamable_http_client(url) as (r, w, *_), ClientSession(r, w) as sess:
            await sess.initialize()
            out = [wire(await sess.call_tool("activate_repo", {"path": str(root)}))]
            calls = [
                sess.call_tool("status", {}),
                sess.call_tool("reindex", {}),
                sess.call_tool("text_edit", {"path": "n.txt", "find": "alpha", "replace": "x"}),
            ]
            out += [wire(x) for x in await asyncio.gather(*calls)]
            return out

    return await asyncio.gather(client(repo_a, False), client(repo_b, True), client(repo_a, False))


def test_http_concurrent_sessions_isolated_and_serialized(tmp_path):
    a = mkrepo(tmp_path, "a", {"n.txt": "alpha\n"})
    b = mkrepo(tmp_path, "b", {"n.txt": "alpha\n"})
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "zhao.mcp_server", "--http", "--port", str(port)],
        env=_env(tmp_path), cwd=str(tmp_path), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 0.2):
                break
            time.sleep(0.1)
        results = asyncio.run(_http_pair(f"http://127.0.0.1:{port}/mcp", a, b))
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    for out in results:
        assert all(not err for err, _ in out), out
    assert results[0][1][1]["repo"] == str(a.resolve())
    assert results[1][1][1]["repo"] == str(b.resolve())
    assert results[2][1][1]["repo"] == str(a.resolve())
