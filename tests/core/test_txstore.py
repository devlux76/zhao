"""Unit tests for the transaction store (spec §6.1 and §6.6)."""

from __future__ import annotations

import hashlib

import pytest

from zhao import txstore
from zhao.txstore import TxError


def _store(tmp_path):
    return txstore.open_txstore(tmp_path / "repo.lbug")


def test_begin_get_roundtrip(tmp_path):
    ts = _store(tmp_path)
    info = txstore.begin(ts, label="refactor", base_gen=7, epoch="e1", now=100.0)
    assert info.state == "open"
    assert info.isolation == "snapshot"
    assert info.label == "refactor"
    assert info.base_gen == 7
    assert info.epoch == "e1"
    assert info.created == info.last_used == 100.0
    assert txstore.get(ts, info.tx, now=101.0) == info
    txstore.close_txstore(ts)


def test_token_format_and_uniqueness(tmp_path):
    ts = _store(tmp_path)
    tokens = {txstore.begin(ts, base_gen=1, epoch="e").tx for _ in range(20)}
    assert len(tokens) == 20
    for token in tokens:
        assert token.startswith("t_")
        assert len(token) == 2 + 32
        int(token[2:], 16)
    txstore.close_txstore(ts)


def test_unknown_tx(tmp_path):
    ts = _store(tmp_path)
    with pytest.raises(TxError) as exc:
        txstore.get(ts, "t_missing")
    assert exc.value.code == "unknown_tx"
    txstore.close_txstore(ts)


def test_invalid_isolation_rejected(tmp_path):
    ts = _store(tmp_path)
    with pytest.raises(TxError) as exc:
        txstore.begin(ts, isolation="read-uncommitted", base_gen=1, epoch="e")
    assert exc.value.code == "invalid_arguments"
    info = txstore.begin(ts, isolation="serializable", base_gen=1, epoch="e")
    assert info.isolation == "serializable"
    txstore.close_txstore(ts)


def test_expiry_by_idle_ttl(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_TX_IDLE_TTL", "10")
    ts = _store(tmp_path)
    info = txstore.begin(ts, base_gen=1, epoch="e", now=1000.0)
    txstore.get(ts, info.tx, now=1010.0)  # exactly the TTL: still open
    with pytest.raises(TxError) as exc:
        txstore.get(ts, info.tx, now=1011.0)
    assert exc.value.code == "tx_expired"
    with pytest.raises(TxError) as exc:
        txstore.get(ts, info.tx, now=1011.5)
    assert exc.value.code == "tx_expired"
    assert txstore.open_txs(ts) == []
    txstore.close_txstore(ts)


def test_touch_resets_idle(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_TX_IDLE_TTL", "10")
    ts = _store(tmp_path)
    info = txstore.begin(ts, base_gen=1, epoch="e", now=1000.0)
    txstore.touch(ts, info.tx, now=1009.0)
    assert txstore.get(ts, info.tx, now=1015.0).last_used == 1009.0
    txstore.close_txstore(ts)


@pytest.mark.parametrize("state", ["aborted", "committed"])
def test_state_errors_after_end(tmp_path, state):
    ts = _store(tmp_path)
    info = txstore.begin(ts, base_gen=1, epoch="e", now=1.0)
    txstore.set_state(ts, info.tx, state, now=2.0)
    with pytest.raises(TxError) as exc:
        txstore.get(ts, info.tx, now=3.0)
    assert exc.value.code == "tx_" + state
    with pytest.raises(TxError) as exc:
        txstore.set_staged(ts, info.tx, "a.py", b"x", now=3.0)
    assert exc.value.code == "tx_" + state
    assert txstore.open_txs(ts) == []
    txstore.close_txstore(ts)


def test_set_base_gen(tmp_path):
    ts = _store(tmp_path)
    info = txstore.begin(ts, base_gen=1, epoch="e")
    txstore.set_base_gen(ts, info.tx, 5)
    assert txstore.get(ts, info.tx).base_gen == 5
    txstore.close_txstore(ts)


def test_pin_file_first_touch_wins(tmp_path):
    ts = _store(tmp_path)
    info = txstore.begin(ts, base_gen=1, epoch="e", now=1.0)
    base = b"print(1)\n"
    sha = hashlib.sha256(base).hexdigest()
    assert txstore.pin_file(ts, info.tx, "a.py", base, now=2.0) == (sha, base)
    # a later call with different on-disk bytes is a no-op
    assert txstore.pin_file(ts, info.tx, "a.py", b"changed", now=3.0) == (sha, base)
    # a file that did not exist: base None, sha None, and it stays that way
    assert txstore.pin_file(ts, info.tx, "new.py", None, now=4.0) == (None, None)
    assert txstore.pin_file(ts, info.tx, "new.py", b"now there", now=5.0) == (None, None)
    files = txstore.files(ts, info.tx)
    assert files["a.py"] == (sha, base, base)  # only pinned: staged equals base
    assert files["new.py"] == (None, None, None)
    txstore.close_txstore(ts)


def test_set_staged_roundtrip_and_delete(tmp_path):
    ts = _store(tmp_path)
    info = txstore.begin(ts, base_gen=1, epoch="e")
    txstore.pin_file(ts, info.tx, "a.py", b"old")
    txstore.set_staged(ts, info.tx, "a.py", b"new")
    assert txstore.files(ts, info.tx)["a.py"][2] == b"new"
    txstore.set_staged(ts, info.tx, "a.py", None)  # staged delete
    sha = hashlib.sha256(b"old").hexdigest()
    assert txstore.files(ts, info.tx)["a.py"] == (sha, b"old", None)
    with pytest.raises(TxError) as exc:
        txstore.set_staged(ts, info.tx, "b.py", b"x")
    assert exc.value.code == "not_pinned"
    txstore.close_txstore(ts)


def test_set_staged_size_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_TX_MAX_BYTES", "10")
    ts = _store(tmp_path)
    info = txstore.begin(ts, base_gen=1, epoch="e")
    txstore.pin_file(ts, info.tx, "a.py", None)
    txstore.pin_file(ts, info.tx, "b.py", None)
    txstore.set_staged(ts, info.tx, "a.py", b"x" * 6)
    with pytest.raises(TxError) as exc:
        txstore.set_staged(ts, info.tx, "b.py", b"y" * 5)  # 6 + 5 > 10
    assert exc.value.code == "tx_too_large"
    # replacing a's blob frees its bytes
    txstore.set_staged(ts, info.tx, "a.py", b"z" * 3)
    txstore.set_staged(ts, info.tx, "b.py", b"y" * 7)  # 3 + 7 == 10 is allowed
    assert txstore.files(ts, info.tx)["b.py"][2] == b"y" * 7
    txstore.close_txstore(ts)


def test_ops_order_and_json_roundtrip(tmp_path):
    ts = _store(tmp_path)
    info = txstore.begin(ts, base_gen=1, epoch="e")
    args = {
        "name_path": "Foo/bar",
        "code": "def bar():\n    return 1\n",
        "opts": {"dry": False, "tags": ["a", 2, None], "nested": {"x": 1.5}},
    }
    first = txstore.add_op(ts, info.tx, "replace_body", args, ["a.py"], ["Foo"])
    second = txstore.add_op(ts, info.tx, "text_edit", {"find": "a"}, ["a.py", "b.py"], [])
    assert (first, second) == (0, 1)
    ops = txstore.ops(ts, info.tx)
    assert [op["op_index"] for op in ops] == [0, 1]
    assert ops[0] == {
        "op_index": 0,
        "tool": "replace_body",
        "args": args,
        "paths": ["a.py"],
        "read_names": ["Foo"],
    }
    assert ops[1]["paths"] == ["a.py", "b.py"]
    assert ops[1]["read_names"] == []
    txstore.close_txstore(ts)


def test_reads_are_deduplicated(tmp_path):
    ts = _store(tmp_path)
    info = txstore.begin(ts, base_gen=1, epoch="e")
    assert txstore.reads(ts, info.tx) == (frozenset(), frozenset())
    txstore.add_reads(ts, info.tx, paths=["a.py", "a.py"], names=["Foo"])
    txstore.add_reads(ts, info.tx, paths=["a.py", "b.py"], names=["Foo", "Bar"])
    paths, names = txstore.reads(ts, info.tx)
    assert paths == frozenset({"a.py", "b.py"})
    assert names == frozenset({"Foo", "Bar"})
    txstore.close_txstore(ts)


def test_busy_at_max_open(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_MAX_OPEN_TX", "2")
    ts = _store(tmp_path)
    first = txstore.begin(ts, base_gen=1, epoch="e")
    txstore.begin(ts, base_gen=1, epoch="e")
    with pytest.raises(TxError) as exc:
        txstore.begin(ts, base_gen=1, epoch="e")
    assert exc.value.code == "busy"
    txstore.set_state(ts, first.tx, "aborted")
    assert txstore.begin(ts, base_gen=1, epoch="e").state == "open"
    txstore.close_txstore(ts)


def test_sweep_expires_idle_and_retains_24h(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_TX_IDLE_TTL", "60")
    ts = _store(tmp_path)
    idle = txstore.begin(ts, base_gen=1, epoch="e", now=0.0)
    busy = txstore.begin(ts, base_gen=1, epoch="e", now=0.0)
    txstore.touch(ts, busy.tx, now=50.0)
    done = txstore.begin(ts, base_gen=1, epoch="e", now=0.0)
    txstore.set_state(ts, done.tx, "committed", now=1.0)
    assert txstore.sweep(ts, now=70.0) == [idle.tx]
    assert txstore.sweep(ts, now=70.0) == []  # nothing newly expired
    with pytest.raises(TxError) as exc:
        txstore.get(ts, idle.tx, now=70.0)
    assert exc.value.code == "tx_expired"
    assert [info.tx for info in txstore.open_txs(ts)] == [busy.tx]
    # the committed tx is kept until it has ended for 24 h
    txstore.sweep(ts, now=1.0 + 24 * 3600 - 1)
    with pytest.raises(TxError) as exc:
        txstore.get(ts, done.tx, now=1.0 + 24 * 3600 - 1)
    assert exc.value.code == "tx_committed"
    txstore.sweep(ts, now=1.0 + 24 * 3600 + 1)
    with pytest.raises(TxError) as exc:
        txstore.get(ts, done.tx, now=1.0 + 24 * 3600 + 1)
    assert exc.value.code == "unknown_tx"
    txstore.close_txstore(ts)


def test_state_survives_reopen(tmp_path):
    store = tmp_path / "repo.lbug"
    ts = txstore.open_txstore(store)
    assert txstore.tx_db_path(store) == tmp_path / "repo.lbug.journal" / "tx.db"
    info = txstore.begin(ts, label="refactor", base_gen=3, epoch="e9")
    txstore.pin_file(ts, info.tx, "a.py", b"base")
    txstore.set_staged(ts, info.tx, "a.py", b"staged")
    txstore.add_op(ts, info.tx, "text_edit", {"find": "x"}, ["a.py"], [])
    txstore.add_reads(ts, info.tx, names=["Foo"])
    txstore.close_txstore(ts)

    again = txstore.open_txstore(store)
    again_info = txstore.get(again, info.tx)
    assert (again_info.label, again_info.base_gen, again_info.epoch) == ("refactor", 3, "e9")
    assert again_info.created == info.created
    assert txstore.files(again, info.tx)["a.py"][2] == b"staged"
    assert [op["tool"] for op in txstore.ops(again, info.tx)] == ["text_edit"]
    assert txstore.reads(again, info.tx)[1] == frozenset({"Foo"})
    assert [t.tx for t in txstore.open_txs(again)] == [info.tx]
    txstore.close_txstore(again)


def test_env_defaults_and_bad_values(monkeypatch):
    for name in ("ZHAO_TX_IDLE_TTL", "ZHAO_TX_MAX_BYTES", "ZHAO_MAX_OPEN_TX"):
        monkeypatch.delenv(name, raising=False)
    assert txstore.idle_ttl() == 1800.0
    assert txstore.max_bytes() == 64 * 1024 * 1024
    assert txstore.max_open() == 256
    monkeypatch.setenv("ZHAO_TX_IDLE_TTL", "soon")
    monkeypatch.setenv("ZHAO_TX_MAX_BYTES", "0")
    monkeypatch.setenv("ZHAO_MAX_OPEN_TX", "-3")
    assert txstore.idle_ttl() == 1800.0
    assert txstore.max_bytes() == 64 * 1024 * 1024
    assert txstore.max_open() == 256
    monkeypatch.setenv("ZHAO_TX_IDLE_TTL", "12.5")
    assert txstore.idle_ttl() == 12.5


def test_handle_is_usable_from_other_threads(tmp_path):
    import threading

    ts = txstore.open_txstore(tmp_path / "repo.lbug")
    try:
        info = txstore.begin(ts, base_gen=1, epoch="e")
        errors: list[BaseException] = []

        def worker(i: int) -> None:
            try:
                txstore.pin_file(ts, info.tx, f"f{i}.txt", b"x")
                txstore.set_staged(ts, info.tx, f"f{i}.txt", b"y" * i)
                txstore.add_op(ts, info.tx, "text_edit", {"i": i}, [f"f{i}.txt"], [])
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert errors == []
        assert len(txstore.files(ts, info.tx)) == 8
        assert [op["op_index"] for op in txstore.ops(ts, info.tx)] == list(range(8))
    finally:
        txstore.close_txstore(ts)
