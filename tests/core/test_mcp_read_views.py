"""MCP read tools run on pooled reader connections (store.read_view, #199 phase 2)."""

from __future__ import annotations

import pytest

from tests.core.test_mcp_and_cli import Ctx, mkrepo, ok
from tests.core.test_tx_and_checks import TxDemoPack
from zhao import mcp_session, plugins, store
from zhao import mcp_server as S
from zhao.plugins import PackRegistry

DEMO = "def foo():\n    return 1\n\ndef bar():\n    return call(foo)\n"

READ_CALLS = [
    ("outline", lambda c: S.outline(c, "a.demo")),
    ("inspect", lambda c: S.inspect(c, "a.demo", "foo")),
    ("where", lambda c: S.where(c, "foo")),
    ("uses", lambda c: S.uses(c, "foo")),
    ("impact", lambda c: S.impact(c, "foo")),
    ("search", lambda c: S.search(c, "foo")),
    ("diagnostics", lambda c: S.diagnostics(c, "a.demo")),
    ("status", lambda c: S.status(c)),
]


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))
    plugins.reset_registry(PackRegistry(packs={"txdemo": TxDemoPack()}))
    mcp_session.set_transport_mode(http=False)
    yield
    for key in list(mcp_session._shared):
        mcp_session._shared[key].refs = 1
        mcp_session._release(key)
    mcp_session._GLOBAL_STATE.clear()
    mcp_session.set_transport_mode(http=False)
    plugins.reset_registry(None)


@pytest.fixture
def active(tmp_path):
    repo = mkrepo(tmp_path, "r", {"a.demo": DEMO})
    c = Ctx()
    ok(S.activate_repo(c, str(repo)))
    yield c, repo
    c.close()


def _count_readers(monkeypatch) -> dict[str, int]:
    calls = {"n": 0}
    orig = store.ReaderPool.get

    def counting(self):
        calls["n"] += 1
        return orig(self)

    monkeypatch.setattr(store.ReaderPool, "get", counting)
    return calls


@pytest.mark.parametrize("name,call", READ_CALLS, ids=[n for n, _ in READ_CALLS])
def test_read_tool_checks_out_reader(active, monkeypatch, name, call):
    c, _ = active
    calls = _count_readers(monkeypatch)
    before = calls["n"]
    ok(call(c))
    assert calls["n"] - before >= 1, f"{name} did not use a reader connection"


def test_write_tool_commit_visible_to_readers(active, monkeypatch):
    c, repo = active
    before_rev = ok(S.outline(c, "a.demo"))["revision"]
    # Since #199 phase 5 write tools plan inside a read view, so they may check out a reader;
    # what matters is that the commit is visible to later reads.
    ok(S.replace_body(c, "a.demo", "foo", "return 42", apply=True))
    assert "return 42" in (repo / "a.demo").read_text()
    after = ok(S.outline(c, "a.demo"))
    assert after["revision"] != before_rev
    assert "return 42" in ok(S.inspect(c, "a.demo", "foo"))["body"]


def test_single_reader_pool_serves_sequential_mixed_reads(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_READ_CONCURRENCY", "1")
    assert store.read_pool_size() == 1
    repo = mkrepo(tmp_path, "r", {"a.demo": DEMO})
    c = Ctx()
    try:
        ok(S.activate_repo(c, str(repo)))
        for i in range(20):
            _, call = READ_CALLS[i % len(READ_CALLS)]
            ok(call(c))
    finally:
        c.close()
