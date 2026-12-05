"""MCP transaction tools: staging with tx=..., commit, undo, conflicts and refusals (#199 phase 6)."""

from __future__ import annotations

from pathlib import Path

from tests.core.test_mcp_and_cli import _isolated, ctxs, mkrepo, ok, refused  # noqa: F401
from tests.core.test_tx_and_checks import TxDemoPack
from zhao import mcp_server as S
from zhao import plugins
from zhao.plugins import PackRegistry

DEMO = "def foo():\n    return 1\n\ndef bar():\n    return 2\n"


def _setup(tmp_path: Path, make):
    plugins.reset_registry(PackRegistry(packs={"txdemo": TxDemoPack()}))
    repo = mkrepo(tmp_path, "r", {"a.demo": DEMO, "b.txt": "b\n"})
    c = make()
    ok(S.activate_repo(c, str(repo)))
    return repo, c


def test_stage_commit_and_undo_batch(tmp_path, ctxs):
    repo, c = _setup(tmp_path, ctxs)
    before_a = (repo / "a.demo").read_text()
    tx = ok(S.begin_transaction(c, label="refactor"))["tx"]
    ok(S.replace_body(c, "a.demo", "foo", "return 10", tx=tx))
    ok(S.replace_body(c, "a.demo", "bar", "return 20", tx=tx))
    ok(S.text_edit(c, "b.txt", "b", "bee", tx=tx))
    assert (repo / "a.demo").read_text() == before_a
    assert (repo / "b.txt").read_text() == "b\n"
    assert len(ok(S.transaction_status(c, tx=tx))["ops"]) == 3
    res = ok(S.commit_transaction(c, tx=tx))
    assert res["applied"] is True and res["batch_id"]
    text = (repo / "a.demo").read_text()
    assert "return 10" in text and "return 20" in text
    assert (repo / "b.txt").read_text() == "bee\n"
    ok(S.undo(c, batch_id=res["batch_id"], apply=True))
    assert (repo / "a.demo").read_text() == before_a
    assert (repo / "b.txt").read_text() == "b\n"


def test_commit_conflict_keeps_tx_open_then_abort(tmp_path, ctxs):
    repo, c = _setup(tmp_path, ctxs)
    tx = ok(S.begin_transaction(c))["tx"]
    ok(S.text_edit(c, "b.txt", "b", "bee", tx=tx))
    ok(S.text_edit(c, "b.txt", "b", "zed", apply=True))
    body = refused(S.commit_transaction(c, tx=tx), "tx_conflict")
    assert body["tx_state"] == "open" and body["conflicts"]
    assert (repo / "b.txt").read_text() == "zed\n"
    ok(S.abort_transaction(c, tx=tx))
    assert (repo / "b.txt").read_text() == "zed\n"


def test_trail_takes_tx_and_packs_staged_bodies(tmp_path, ctxs):
    """Trail joins the tx read surface: staged bodies, committed tag (Q6)."""
    repo, c = _setup(tmp_path, ctxs)
    tx = ok(S.begin_transaction(c))["tx"]
    ok(S.replace_body(c, "a.demo", "foo", "return 111", tx=tx))

    body = ok(S.trail(c, "foo", names=["foo"], tx=tx))

    assert body["tx_view"] == "committed"
    res = body["results"]
    assert "return 111" in res["trail"]
    assert any(item.get("overlay") for item in res["items"])
    assert (repo / "a.demo").read_text() == DEMO


def test_rename_with_tx_is_refused_and_unknown_tx(tmp_path, ctxs):
    repo, c = _setup(tmp_path, ctxs)
    tx = ok(S.begin_transaction(c))["tx"]
    body = refused(S.rename(c, "a.demo", "foo", "baz", tx=tx), "unsupported_in_tx")
    assert body["error"]["tx"] == tx
    refused(S.text_edit(c, "b.txt", "b", "x", tx="nope"), "unknown_tx")
    refused(S.replace_body(c, "a.demo", "foo", "return 3", tx="nope"), "unknown_tx")
    assert (repo / "a.demo").read_text() == DEMO
