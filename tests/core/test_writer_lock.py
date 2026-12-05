"""The store writer lock: writes serialize on it, reads never wait for it."""

from __future__ import annotations

import threading
import time
from typing import Any

from zhao import committer, store


def _open(tmp_path):
    s, _ = store.open_store(tmp_path / "g")
    return s


def _try_from_other_thread(s, timeout: float) -> bool:
    """Try to take the writer lock on a fresh thread; release it there if taken."""
    out: dict[str, bool] = {}

    def run() -> None:
        out["ok"] = s.writer_lock.acquire(timeout=timeout)
        if out["ok"]:
            s.writer_lock.release()

    t = threading.Thread(target=run)
    t.start()
    t.join()
    return out["ok"]


def test_reads_do_not_wait_for_writer(tmp_path):
    s = _open(tmp_path)
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with s.writer_lock:
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert held.wait(5)
        out: dict[str, Any] = {}

        def read() -> None:
            out["rows"] = store.rows(s, "MATCH (f:File) RETURN count(f)")

        reader = threading.Thread(target=read)
        started = time.monotonic()
        reader.start()
        reader.join(2)
        assert not reader.is_alive(), "read blocked behind the writer lock"
        assert time.monotonic() - started < 2
        assert len(out["rows"]) == 1
    finally:
        release.set()
        holder.join()


def test_committer_for_uses_writer_lock_and_is_shared(tmp_path):
    s = _open(tmp_path)
    assert committer.committer_for(s).lock is s.writer_lock
    barrier = threading.Barrier(8)
    seen: list[committer.Committer] = []
    seen_lock = threading.Lock()

    def grab() -> None:
        barrier.wait()
        c = committer.committer_for(s)
        with seen_lock:
            seen.append(c)

    threads = [threading.Thread(target=grab) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(seen) == 8
    assert all(c is seen[0] for c in seen)
    assert seen[0] is committer.committer_for(s)


def test_write_tx_holds_writer_lock(tmp_path):
    s = _open(tmp_path)
    with store.write_tx(s):
        assert _try_from_other_thread(s, 0.2) is False
    assert _try_from_other_thread(s, 0.2) is True
