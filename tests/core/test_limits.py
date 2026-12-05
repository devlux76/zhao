"""Unit tests for zhao.limits: env parsing, occupancy, blocking and status shape."""

from __future__ import annotations

import os
import threading

import pytest

from zhao import limits, store


@pytest.fixture(autouse=True)
def _fresh_limits():
    limits.reset()
    yield
    limits.reset()


def test_env_bogus_and_zero_fall_back_to_default(monkeypatch):
    monkeypatch.setenv("ZHAO_CHECK_CONCURRENCY", "bogus")
    assert limits.checks().size == 2
    limits.reset()
    monkeypatch.setenv("ZHAO_CHECK_CONCURRENCY", "0")
    assert limits.checks().size == 2
    limits.reset()
    monkeypatch.setenv("ZHAO_CHECK_CONCURRENCY", "3")
    assert limits.checks().size == 3


def test_read_and_write_defaults_match_spec(monkeypatch):
    monkeypatch.delenv("ZHAO_READ_CONCURRENCY", raising=False)
    monkeypatch.delenv("ZHAO_WRITE_CONCURRENCY", raising=False)
    assert limits.reads().size == store.read_pool_size()
    limits.reset()
    assert limits.writes().size == min(16, 2 * (os.cpu_count() or 1))


def test_reader_pool_has_write_headroom(monkeypatch):
    monkeypatch.setenv("ZHAO_READ_CONCURRENCY", "2")
    monkeypatch.setenv("ZHAO_WRITE_CONCURRENCY", "3")
    assert store.read_pool_size() == 2
    assert store.write_pool_size() == 3
    assert store.reader_pool_size() == 5


def test_in_use_counts_while_held():
    lim = limits.Limit("t", 2)
    assert lim.snapshot() == {"limit": 2, "in_use": 0, "waiting": 0}
    with lim:
        assert lim.snapshot() == {"limit": 2, "in_use": 1, "waiting": 0}
        with lim:
            assert lim.snapshot() == {"limit": 2, "in_use": 2, "waiting": 0}
        assert lim.snapshot() == {"limit": 2, "in_use": 1, "waiting": 0}
    assert lim.snapshot() == {"limit": 2, "in_use": 0, "waiting": 0}


def test_third_holder_blocks_until_one_releases():
    lim = limits.Limit("t", 2)
    lim.__enter__()
    lim.__enter__()
    entered = threading.Event()

    def third() -> None:
        with lim:
            entered.set()

    worker = threading.Thread(target=third, daemon=True)
    worker.start()
    assert not entered.wait(0.2)
    assert lim.snapshot() == {"limit": 2, "in_use": 2, "waiting": 1}
    lim.__exit__(None, None, None)
    assert entered.wait(5)
    worker.join(5)
    lim.__exit__(None, None, None)
    assert lim.snapshot() == {"limit": 2, "in_use": 0, "waiting": 0}


def test_status_shape(monkeypatch):
    monkeypatch.setenv("ZHAO_READ_CONCURRENCY", "5")
    monkeypatch.setenv("ZHAO_WRITE_CONCURRENCY", "3")
    monkeypatch.setenv("ZHAO_CHECK_CONCURRENCY", "1")
    assert limits.status() == {
        "reads": {"limit": 5, "in_use": 0, "waiting": 0},
        "writes": {"limit": 3, "in_use": 0, "waiting": 0},
        "checks": {"limit": 1, "in_use": 0, "waiting": 0},
    }
