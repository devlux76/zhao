"""VersionStore retained bytes and reader-generation pruning on GraphStore."""

from __future__ import annotations

import hashlib
import threading

import pytest

from zhao import store


def _open(tmp_path):
    s, _ = store.open_store(tmp_path / "g")
    return s


def test_retain_get_and_max_gen(tmp_path):
    vs = store.VersionStore()
    sha = vs.retain(b"abc", 3)
    assert sha == hashlib.sha256(b"abc").hexdigest()
    assert vs.get(sha) == b"abc"
    assert vs.get("0" * 64) is None
    assert len(vs) == 1
    # Re-retaining keeps the max retired gen: a lower gen does not lower it.
    assert vs.retain(b"abc", 5) == sha
    assert vs.retain(b"abc", 2) == sha
    assert len(vs) == 1
    assert vs.prune(4) == 0
    assert vs.get(sha) == b"abc"
    assert vs.prune(5) == 1
    assert vs.get(sha) is None


def test_prune_boundary_is_inclusive(tmp_path):
    vs = store.VersionStore()
    a = vs.retain(b"a", 3)
    b = vs.retain(b"b", 4)
    c = vs.retain(b"c", 5)
    assert vs.prune(4) == 2
    assert vs.get(a) is None
    assert vs.get(b) is None
    assert vs.get(c) == b"c"
    assert len(vs) == 1


def test_prune_none_drops_all(tmp_path):
    vs = store.VersionStore()
    vs.retain(b"x", 1)
    vs.retain(b"y", 9)
    assert vs.prune(None) == 2
    assert len(vs) == 0


def test_byte_cap_evicts_lowest_gen_first(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_VERSION_BYTES", "10")
    vs = store.VersionStore()
    a = vs.retain(b"aaaa", 1)
    b = vs.retain(b"bbbb", 2)
    assert len(vs) == 2
    c = vs.retain(b"cccc", 3)  # 12 bytes > 10: oldest (gen 1) goes first
    assert vs.get(a) is None
    assert vs.get(b) == b"bbbb"
    assert vs.get(c) == b"cccc"
    assert len(vs) == 2


def test_retain_version_tags_next_generation(tmp_path):
    s = _open(tmp_path)
    try:
        g = s._gen
        sha = store.retain_version(s, b"tagged")
        assert store.version_bytes(s, sha) == b"tagged"
        assert s.versions.prune(g) == 0  # retired by the commit publishing g + 1
        assert store.version_bytes(s, sha) == b"tagged"
        assert s.versions.prune(g + 1) == 1
        assert store.version_bytes(s, sha) is None
    finally:
        store.close_store(s)


_MERGE_META = "MERGE (m:Meta {k: $k}) SET m.v = $v"


def test_reader_keeps_retained_version_until_closed(tmp_path):
    s = _open(tmp_path)
    try:
        g = s.snapshot.gen
        entered = threading.Event()
        done = threading.Event()
        seen: list[int] = []

        def reader():
            with store.read_view(s):
                seen.append(s.snapshot.gen)
                entered.set()
                done.wait(5)

        t = threading.Thread(target=reader)
        t.start()
        try:
            assert entered.wait(5)
            assert s._active_gens[g] == 1
            sha = store.retain_version(s, b"old")
            with store.write_tx(s):
                store.rows(s, _MERGE_META, {"k": "vs", "v": "1"})
            assert s._gen == g + 1
            # Reader is still bound to gen g, which needs the retired bytes.
            assert store.version_bytes(s, sha) == b"old"
        finally:
            done.set()
            t.join(5)
        assert seen == [g]
        assert not s._active_gens
        assert store.version_bytes(s, sha) is None
    finally:
        store.close_store(s)


def test_no_readers_drops_retained_version_at_next_commit(tmp_path):
    s = _open(tmp_path)
    try:
        sha = store.retain_version(s, b"stale")
        assert store.version_bytes(s, sha) == b"stale"
        with store.write_tx(s):
            store.rows(s, _MERGE_META, {"k": "solo", "v": "1"})
        assert store.version_bytes(s, sha) is None
    finally:
        store.close_store(s)


def test_reader_exit_mid_commit_keeps_pending_version(tmp_path):
    """A reader leaving while a commit is in its write window must not drop that commit's
    retained pre-image: the commit has not published, so a new reader still gets the old
    snapshot and needs the old bytes."""
    s = _open(tmp_path)
    try:
        with store.read_view(s):
            pass
        sha = store.retain_version(s, b"pre-image of pending commit")
        with store.read_view(s):
            assert store.version_bytes(s, sha) is not None
        assert store.version_bytes(s, sha) is not None
        with store.write_tx(s):
            store.rows(s, "MERGE (m:Meta {k: $k}) SET m.v = $v", {"k": "x", "v": "1"})
        assert store.version_bytes(s, sha) is None
    finally:
        store.close_store(s)
