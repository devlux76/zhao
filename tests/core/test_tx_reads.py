"""Reads inside a transaction: staged overlay views and serializable read tracking (spec 6.2, 6.3)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from tests.core.test_mcp_and_cli import _isolated, ctxs, mkrepo, ok, refused  # noqa: F401
from tests.core.test_tx_and_checks import TxDemoPack, _activate, _registry
from zhao import mcp_server as S
from zhao import nav, plugins, txn, txstore
from zhao.plugins import PackRegistry

DEMO = "def foo():\n    return 1\n"
OTHER = "def baz():\n    return 4\n"
NEW_BAR = "def bar():\n    return 3\n"


def _stage_new_bar(repo: nav.Repo, reg: PackRegistry, isolation: str = "snapshot") -> str:
    tx = txn.begin(repo, isolation=isolation)["tx"]
    res = txn.stage(
        repo, tx, "insert_adjacent",
        [{"op": "insert_adjacent", "path": "a.demo", "name_path": "foo",
          "position": "after", "code": "def bar():\n    return 3\n"}],
        pack_registry=reg,
    )
    assert res.get("error") is None, res
    return tx


def _names(rows: list) -> list[str]:
    return [row["name_path"] for row in rows]


def test_outline_overlay_lists_staged_symbol_without_touching_disk(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": DEMO, "c.demo": OTHER}, reg)
    disk = (repo.root / "a.demo").read_bytes()
    tx = _stage_new_bar(repo, reg)
    overlay = txn.read_overlay(repo, tx)
    assert set(overlay) == {"a.demo"}

    res = nav.outline(repo, "a.demo", pack_registry=reg, overlay=overlay)
    assert "bar" in _names(res["symbols"])
    assert res["overlay"] is True
    assert res["revision"] == hashlib.sha256(overlay["a.demo"]).hexdigest()
    assert all(sym["id"] < 0 for sym in res["symbols"])
    assert (repo.root / "a.demo").read_bytes() == disk

    committed = nav.outline(repo, "a.demo", pack_registry=reg)
    assert "bar" not in _names(committed["symbols"])
    assert "overlay" not in committed


def test_inspect_overlay_returns_staged_body_and_unstaged_file_is_unchanged(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": DEMO, "c.demo": OTHER}, reg)
    tx = _stage_new_bar(repo, reg)
    overlay = txn.read_overlay(repo, tx)

    rec = nav.inspect(repo, "a.demo", "bar", pack_registry=reg, overlay=overlay)
    assert rec["overlay"] is True
    assert "return 3" in rec["body"]
    assert rec["revision"] == hashlib.sha256(overlay["a.demo"]).hexdigest()

    plain = nav.inspect(repo, "c.demo", "baz", pack_registry=reg)
    with_overlay = nav.inspect(repo, "c.demo", "baz", pack_registry=reg, overlay=overlay)
    assert with_overlay == plain
    assert "overlay" not in with_overlay


def test_diagnostics_overlay_parses_staged_bytes(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": DEMO}, reg)
    tx = _stage_new_bar(repo, reg)
    overlay = txn.read_overlay(repo, tx)
    res = nav.diagnostics(repo, "a.demo", pack_registry=reg, overlay=overlay)
    assert res["overlay"] is True
    assert res["revision"] == hashlib.sha256(overlay["a.demo"]).hexdigest()
    assert res["graph_stale"] is True
    assert res["indexed_revision"] != res["revision"]


def test_read_overlay_and_reads_on_aborted_tx_refuse(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": DEMO}, reg)
    tx = _stage_new_bar(repo, reg)
    txn.abort(repo, tx)
    with pytest.raises(txstore.TxError) as caught:
        txn.read_overlay(repo, tx)
    assert caught.value.code == "tx_aborted"
    with pytest.raises(txstore.TxError):
        txn.record_reads(repo, tx, names=("foo",))


def test_record_reads_tracks_only_serializable_transactions(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": DEMO}, reg)
    ts = txn.txstore_for(repo)

    ser = txn.begin(repo, isolation="serializable")["tx"]
    txn.record_reads(repo, ser, paths=("a.demo",), names=("bar",))
    paths, names = txstore.reads(ts, ser)
    assert paths == {"a.demo"} and names == {"bar"}

    snap = txn.begin(repo)["tx"]
    txn.record_reads(repo, snap, paths=("a.demo",), names=("bar",))
    assert txstore.reads(ts, snap) == (frozenset(), frozenset())


@pytest.fixture
def mcp_repo(tmp_path: Path, ctxs):  # noqa: F811
    plugins.reset_registry(PackRegistry(packs={"txdemo": TxDemoPack()}))
    repo = mkrepo(tmp_path, "r", {"a.demo": DEMO, "b.txt": "b\n"})
    c = ctxs()
    ok(S.activate_repo(c, str(repo)))
    return repo, c


def test_mcp_outline_and_inspect_with_tx_show_staged_symbols(mcp_repo):
    _, c = mcp_repo
    tx = ok(S.begin_transaction(c))["tx"]
    ok(S.insert_adjacent(c, "a.demo", "foo", "after", NEW_BAR, tx=tx))
    body = ok(S.outline(c, "a.demo", tx=tx))
    assert "bar" in _names(body["symbols"]) and body["overlay"] is True
    assert "return 3" in ok(S.inspect(c, "a.demo", "bar", tx=tx))["body"]
    assert "bar" not in _names(ok(S.outline(c, "a.demo"))["symbols"])


def test_mcp_where_with_tx_reports_committed_view(mcp_repo):
    _, c = mcp_repo
    tx = ok(S.begin_transaction(c))["tx"]
    body = ok(S.where(c, "foo", tx=tx))
    assert body["tx_view"] == "committed"
    assert _names(body["results"]) == ["foo"]
    assert isinstance(ok(S.where(c, "foo")), list)


def test_mcp_serializable_tx_records_path_and_name_snapshot_does_not(mcp_repo):
    _, c = mcp_repo
    repo_obj, err = S._active(c, None)
    assert err is None
    ts = txn.txstore_for(repo_obj)

    ser = ok(S.begin_transaction(c, isolation="serializable"))["tx"]
    ok(S.outline(c, "a.demo", tx=ser))
    ok(S.where(c, "foo", tx=ser))
    paths, names = txstore.reads(ts, ser)
    assert "a.demo" in paths and "foo" in names

    snap = ok(S.begin_transaction(c))["tx"]
    ok(S.outline(c, "a.demo", tx=snap))
    ok(S.where(c, "foo", tx=snap))
    assert txstore.reads(ts, snap) == (frozenset(), frozenset())


def test_mcp_read_with_aborted_tx_is_refused(mcp_repo):
    _, c = mcp_repo
    tx = ok(S.begin_transaction(c))["tx"]
    ok(S.abort_transaction(c, tx=tx))
    refused(S.outline(c, "a.demo", tx=tx), "tx_aborted")
    refused(S.where(c, "foo", tx=tx), "tx_aborted")
