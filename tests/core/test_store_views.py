"""Reader pool, read_view snapshots, and explicit write_tx transactions on GraphStore."""

from __future__ import annotations

import threading
import time

import pytest

from zhao import store

_CREATE_META = "CREATE (m:Meta {k: $k, v: $v})"
_MATCH_META = "MATCH (m:Meta {k: $k}) RETURN m.v"


def _open(tmp_path):
    s, _ = store.open_store(tmp_path / "g")
    return s


def _vals(s, key: str, *, in_view: bool = False) -> list:
    if in_view:
        with store.read_view(s):
            return store.rows(s, _MATCH_META, {"k": key})
    return store.rows(s, _MATCH_META, {"k": key})


def test_read_view_isolated_from_uncommitted_write(tmp_path):
    s = _open(tmp_path)
    try:
        wrote = threading.Event()
        go = threading.Event()
        errors: list[BaseException] = []

        def writer():
            try:
                with store.write_tx(s):
                    store.rows(s, _CREATE_META, {"k": "iso", "v": "1"})
                    wrote.set()
                    go.wait(5)
            except BaseException as exc:  # surfaced below
                errors.append(exc)

        t = threading.Thread(target=writer)
        t.start()
        assert wrote.wait(5)
        with store.read_view(s):
            assert store.rows(s, _MATCH_META, {"k": "iso"}) == []
            go.set()
            t.join(5)
            assert not errors
            # Snapshot taken before the commit: still invisible inside this view.
            assert store.rows(s, _MATCH_META, {"k": "iso"}) == []
        # A fresh view after the commit sees the row.
        assert _vals(s, "iso", in_view=True) == [["1"]]
        assert _vals(s, "iso") == [["1"]]
    finally:
        store.close_store(s)


def test_nested_write_tx_exception_rolls_back_outer(tmp_path):
    s = _open(tmp_path)
    try:
        with pytest.raises(ValueError, match="boom"):
            with store.write_tx(s):
                store.rows(s, _CREATE_META, {"k": "outer", "v": "a"})
                with store.write_tx(s):
                    store.rows(s, _CREATE_META, {"k": "inner", "v": "b"})
                    raise ValueError("boom")
        assert _vals(s, "outer") == []
        assert _vals(s, "inner") == []
        # The connection is usable again after the rollback.
        with store.write_tx(s):
            store.rows(s, _CREATE_META, {"k": "after", "v": "c"})
        assert _vals(s, "after") == [["c"]]
    finally:
        store.close_store(s)


def test_clean_nested_write_tx_commits_once(tmp_path):
    s = _open(tmp_path)
    try:
        with store.write_tx(s):
            store.rows(s, _CREATE_META, {"k": "outer", "v": "a"})
            with store.write_tx(s):
                store.rows(s, _CREATE_META, {"k": "inner", "v": "b"})
        assert _vals(s, "outer") == [["a"]]
        assert _vals(s, "inner") == [["b"]]
    finally:
        store.close_store(s)


def test_write_tx_inside_read_view_raises(tmp_path):
    s = _open(tmp_path)
    try:
        with store.read_view(s):
            with pytest.raises(RuntimeError, match="write_tx inside read_view"):
                with store.write_tx(s):
                    pass
    finally:
        store.close_store(s)


def test_reader_pool_bounds_concurrent_views(tmp_path, monkeypatch):
    # The pool is reads + writes (write-path planning borrows a reader); pin both
    # to keep this test's two-connection budget explicit.
    monkeypatch.setenv("ZHAO_READ_CONCURRENCY", "1")
    monkeypatch.setenv("ZHAO_WRITE_CONCURRENCY", "1")
    s = _open(tmp_path)
    releases = [threading.Event() for _ in range(3)]
    entered = [threading.Event() for _ in range(3)]
    threads: list[threading.Thread] = []

    def reader(i: int) -> None:
        with store.read_view(s):
            entered[i].set()
            releases[i].wait(5)

    try:
        assert s.readers is not None and s.readers._size == 2
        for i in range(3):
            threads.append(threading.Thread(target=reader, args=(i,)))
        threads[0].start()
        threads[1].start()
        assert entered[0].wait(2) and entered[1].wait(2)
        threads[2].start()
        # Pool is exhausted: the third view must wait.
        assert not entered[2].wait(0.3)
        released_at = time.monotonic()
        releases[0].set()
        assert entered[2].wait(1.0)
        assert time.monotonic() - released_at < 1.0
    finally:
        for ev in releases:
            ev.set()
        for t in threads:
            t.join(5)
        store.close_store(s)


def test_fts_query_inside_read_view(tmp_path):
    s = _open(tmp_path)
    try:
        with store.write_tx(s):
            store.rows(
                s,
                "CREATE (s:Symbol {id: $id, file: $f, name_path: $np, kind: $k, "
                "start_byte: 0, end_byte: 1, body_start: 0, body_end: 1, "
                "sig_hash: 'x', body_status: 'ok', signature: NULL})",
                {"id": 4242, "f": "a.py", "np": "foo", "k": "function"},
            )
        with store.read_view(s):
            hits = store.rows(
                s,
                "CALL QUERY_FTS_INDEX('Symbol', 'symbol_fts', $q, top := 20) RETURN *",
                {"q": "foo"},
            )
        assert any(isinstance(row[0], dict) and row[0].get("id") == 4242 for row in hits), hits
    finally:
        store.close_store(s)


def test_close_store_closes_pool_connections(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_READ_CONCURRENCY", "2")
    s = _open(tmp_path)
    with store.read_view(s):
        store.rows(s, _MATCH_META, {"k": "none"})
    pool = s.readers
    assert pool is not None
    conns = list(pool._all)
    assert len(conns) == 1
    store.close_store(s)
    assert pool._closed
    with pytest.raises(RuntimeError, match="closed"):
        pool.get()
    with pytest.raises(Exception):
        conns[0].execute("RETURN 1")
