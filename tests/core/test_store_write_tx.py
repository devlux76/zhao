"""Store write primitives compose into one outer write_tx (replace_file, remove_file, set_resolved)."""

from __future__ import annotations

import threading

import pytest

from zhao import store
from zhao.sdk import CALL_REF_KIND, ExtractedRef, ExtractedSymbol


def _open(tmp_path):
    s, _ = store.open_store(tmp_path / "g")
    return s


def _put(s, path: str, names: list[str], sha: str = "s1", refs=(), resolve=None) -> None:
    syms = [
        ExtractedSymbol(n, "function", i * 10, i * 10 + 9, i * 10 + 5, i * 10 + 9)
        for i, n in enumerate(names)
    ]
    store.replace_file(
        s,
        path,
        "toy",
        sha,
        1,
        syms,
        list(refs),
        [],
        resolve or (lambda p, r: None),
        lambda m: None,
    )


def _symbols(s, path: str, *, in_view: bool = False) -> list:
    def _q():
        return [
            r[0]
            for r in store.rows(
                s,
                "MATCH (f:File {path: $p})-[:DEFINES]->(s:Symbol) "
                "RETURN s.name_path ORDER BY s.name_path",
                {"p": path},
            )
        ]

    if in_view:
        with store.read_view(s):
            return _q()
    return _q()


def test_replace_file_alone_commits(tmp_path):
    s = _open(tmp_path)
    try:
        _put(s, "a.toy", ["alpha", "beta"])
        assert _symbols(s, "a.toy") == ["alpha", "beta"]
    finally:
        store.close_store(s)


def test_replace_file_in_rolled_back_outer_tx_keeps_previous_graph(tmp_path):
    s = _open(tmp_path)
    try:
        _put(s, "a.toy", ["old"], sha="s1")
        s._file_cache = {}
        with pytest.raises(RuntimeError, match="boom"):
            with store.write_tx(s):
                _put(s, "a.toy", ["new"], sha="s2")
                raise RuntimeError("boom")
        assert "old" in _symbols(s, "a.toy")
        assert "new" not in _symbols(s, "a.toy")
        assert s._file_cache is None
    finally:
        store.close_store(s)


def test_two_replace_files_in_one_outer_tx_visible_only_after_commit(tmp_path):
    s = _open(tmp_path)
    try:
        first_done = threading.Event()
        go = threading.Event()
        errors: list[BaseException] = []

        def writer():
            try:
                with store.write_tx(s):
                    _put(s, "a.toy", ["a1"])
                    first_done.set()
                    go.wait(5)
                    _put(s, "b.toy", ["b1"])
            except BaseException as exc:  # surfaced below
                errors.append(exc)

        t = threading.Thread(target=writer)
        t.start()
        assert first_done.wait(5)
        with store.read_view(s):
            assert _symbols(s, "a.toy") == []
            go.set()
            t.join(5)
            assert not errors
            # Snapshot taken mid-transaction: neither file is visible yet.
            assert _symbols(s, "a.toy") == []
            assert _symbols(s, "b.toy") == []
        assert _symbols(s, "a.toy", in_view=True) == ["a1"]
        assert _symbols(s, "b.toy", in_view=True) == ["b1"]
    finally:
        store.close_store(s)


def test_remove_file_in_rolled_back_outer_tx_keeps_file(tmp_path):
    s = _open(tmp_path)
    try:
        _put(s, "a.toy", ["keep"])
        with pytest.raises(RuntimeError, match="boom"):
            with store.write_tx(s):
                store.remove_file(s, "a.toy")
                raise RuntimeError("boom")
        assert _symbols(s, "a.toy") == ["keep"]
        files = store.rows(s, "MATCH (f:File {path: $p}) RETURN f.path", {"p": "a.toy"})
        assert files == [["a.toy"]]
    finally:
        store.close_store(s)


def test_set_resolved_in_rolled_back_outer_tx_leaves_flag_unchanged(tmp_path):
    s = _open(tmp_path)
    try:
        _put(s, "a.toy", ["target"])
        ref = ExtractedRef("target", CALL_REF_KIND, 0, 6, None)
        _put(s, "b.toy", [], refs=[ref])
        rid = store.rows(s, "MATCH (r:Ref {file: $f}) RETURN r.id", {"f": "b.toy"})[0][0]
        sid = store.rows(s, "MATCH (s:Symbol {file: $f}) RETURN s.id", {"f": "a.toy"})[0][0]
        resolved = "MATCH (r:Ref {id: $rid}) RETURN r.resolved"
        assert store.rows(s, resolved, {"rid": rid}) == [[False]]
        with pytest.raises(RuntimeError, match="boom"):
            with store.write_tx(s):
                store.set_resolved(s, rid, sid)
                raise RuntimeError("boom")
        assert store.rows(s, resolved, {"rid": rid}) == [[False]]
    finally:
        store.close_store(s)
