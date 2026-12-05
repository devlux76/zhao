"""Thread-safety checks: reader pool drain, late returners, and the plugin registry lock."""

from __future__ import annotations

import threading
import time

import pytest

from zhao import plugins, store
from zhao.plugins import PackRegistry


def _open(tmp_path):
    s, _ = store.open_store(tmp_path / "g")
    return s


def test_close_waits_for_checked_out_reader(tmp_path):
    s = _open(tmp_path)
    try:
        pool = s.readers
        got = threading.Event()
        stamps = {}

        def reader():
            conn = pool.get()
            stamps["got"] = time.monotonic()
            got.set()
            time.sleep(0.3)
            stamps["put"] = time.monotonic()  # taken just before put() returns it
            pool.put(conn)

        t = threading.Thread(target=reader)
        t.start()
        assert got.wait(5)
        pool.close()  # default drain budget (30 s): must wait for the reader's put
        stamps["closed"] = time.monotonic()
        t.join(5)
        assert stamps["closed"] >= stamps["put"]
        assert stamps["closed"] - stamps["got"] >= 0.25
        with pytest.raises(RuntimeError):
            pool.get()
    finally:
        store.close_store(s)


def test_put_after_timed_out_close_closes_late_connection(tmp_path):
    s = _open(tmp_path)
    try:
        pool = s.readers
        conn = pool.get()
        t0 = time.monotonic()
        pool.close(drain_s=0.05)  # budget runs out while conn is still checked out
        assert time.monotonic() - t0 < 5
        pool.put(conn)  # late returner: closes the connection, no error
        assert conn not in pool._all
        with pytest.raises(RuntimeError):
            pool.get()
    finally:
        store.close_store(s)


def test_registry_discovers_once_under_concurrency(monkeypatch):
    calls = []

    def slow_discover(*args, **kwargs):
        calls.append(1)
        time.sleep(0.2)
        return PackRegistry(packs={})

    monkeypatch.setattr(plugins, "discover_packs", slow_discover)
    plugins.reset_registry(None)
    try:
        n = 16
        barrier = threading.Barrier(n)
        results: list = [None] * n

        def worker(i):
            barrier.wait()
            results[i] = plugins.registry()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert len(calls) == 1
        assert all(r is results[0] for r in results)
    finally:
        monkeypatch.undo()
        plugins.reset_registry(None)
