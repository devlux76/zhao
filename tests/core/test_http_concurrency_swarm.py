"""Swarm stress guard for the in-process HTTP concurrency harness (issue #199).

Several concurrent clients run a mixed read/edit workload against one repo. The invariants
must hold under the per-repo lock today and must keep holding once that lock is removed.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import os
import random
import sqlite3

import pytest

from tests.core.concurrency_harness import call, client, demo_registry, demo_repo, serve_http


def _functions(text: str) -> dict[str, str]:
    """Map each top-level ``def`` to the source of its single returned expression."""
    funcs: dict[str, str] = {}
    for node in ast.parse(text).body:
        assert isinstance(node, ast.FunctionDef), ast.dump(node)
        assert len(node.body) == 1 and isinstance(node.body[0], ast.Return), node.name
        funcs[node.name] = ast.unparse(node.body[0].value)
    return funcs


READ_TOOLS = ("outline", "where", "uses", "search")
EDITABLE = ("f0", "f2")
N_FILES = 6


@pytest.fixture(autouse=True)
def _state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))
    # Keep every batch so the whole swarm can be undone (default retention is 20).
    monkeypatch.setenv("ZHAO_UNDO_ENTRIES", "100000")


async def _client_run(
    url: str, root, ci: int, tasks: int, files: list[str],
) -> tuple[list[tuple[str, str, int, str]], int]:
    """One client: ``tasks`` random reads/edits. Returns (applied edits, stale count)."""
    rng = random.Random(199 + ci)
    applied: list[tuple[str, str, int, str]] = []
    stale = 0
    async with client(url, root) as sess:
        for k in range(tasks):
            path = rng.choice(files)
            if rng.random() < 0.7:
                tool = rng.choice(READ_TOOLS)
                args = {
                    "outline": {"path": path},
                    "where": {"name": "f1"},
                    "uses": {"name_path": "f0"},
                    "search": {"query": "f0"},
                }[tool]
                is_error, body = await call(sess, tool, **args)
                assert not is_error, (tool, args, body)
                continue
            name = rng.choice(EDITABLE)
            is_error, body = await call(sess, "inspect", path=path, name_path=name)
            assert not is_error, (path, name, body)
            revision = body["revision"]
            value = 100000 * (ci + 1) + k  # unique across all clients and tasks
            is_error, body = await call(
                sess, "replace_body", path=path, name_path=name,
                code=f"return {value}", revision=revision, apply=True,
            )
            if is_error:
                assert body["error"]["code"] == "stale_revision", (path, name, body)
                stale += 1
                continue
            assert body["applied"] is True, (path, name, body)
            applied.append((path, name, value, body["batch_id"]))
    return applied, stale


def test_swarm_mixed_workload_invariants(tmp_path):
    clients = int(os.environ.get("ZHAO_SWARM_CLIENTS", 8))
    tasks = int(os.environ.get("ZHAO_SWARM_TASKS", 25))
    root = demo_repo(tmp_path, n_files=N_FILES)
    files = sorted(p.name for p in root.glob("*.demo"))
    original = {name: (root / name).read_bytes() for name in files}
    orig_funcs = {name: _functions(original[name].decode("utf-8")) for name in files}
    state = tmp_path / "state"

    async def run_swarm(url: str):
        async with client(url, root) as sess:
            is_error, activation = await call(sess, "activate_repo", path=str(root))
            assert not is_error, activation
        results = await asyncio.gather(
            *(_client_run(url, root, ci, tasks, files) for ci in range(clients))
        )
        return activation, results

    async def undo_and_check(url: str, batches: list[str]):
        async with client(url, root) as sess:
            for batch in batches:
                is_error, body = await call(sess, "undo", batch_id=batch, apply=True)
                assert not is_error, (batch, body)
            is_error, status = await call(sess, "status")
            assert not is_error, status
            is_error, rebuilt = await call(sess, "reindex")
            assert not is_error, rebuilt
            return status, rebuilt

    with serve_http(demo_registry()) as url:
        activation, results = asyncio.run(run_swarm(url))

    applied = [edit for edits, _ in results for edit in edits]
    stale = sum(count for _, count in results)
    print(f"swarm clients={clients} tasks={tasks} applied={len(applied)} stale_revision={stale}")
    assert applied, "swarm applied no edits"
    assert len({batch for *_, batch in applied}) == len(applied), "batch ids not unique"

    # Commit order straight from the journal: first committed row id per batch.
    db = next(state.glob("repos/*.journal/journal.db"))
    with contextlib.closing(sqlite3.connect(db)) as conn:
        order = [
            row[0] for row in conn.execute(
                "SELECT batch_id FROM undo_entries WHERE committed = 1 "
                "GROUP BY batch_id ORDER BY MIN(id)"
            )
        ]
    assert sorted(order) == sorted(batch for *_, batch in applied), "journal/batch mismatch"
    rank = {batch: i for i, batch in enumerate(order)}

    # Per-symbol history of applied values in commit order.
    history: dict[tuple[str, str], list[tuple[int, int]]] = {}
    for path, name, value, batch in applied:
        history.setdefault((path, name), []).append((rank[batch], value))

    # a) Fidelity and b) no lost writes.
    texts = {name: (root / name).read_text(encoding="utf-8") for name in files}
    for name in files:
        funcs = _functions(texts[name])
        assert set(funcs) == {"f0", "f1", "f2"}, (name, funcs)
        assert funcs["f1"] == "f0()", (name, funcs)
        for fn in EDITABLE:
            key = (name, fn)
            if key not in history:
                assert funcs[fn] == orig_funcs[name][fn], (name, fn, funcs[fn])
                continue
            values = {str(value) for _, value in history[key]}
            assert funcs[fn] in values, (name, fn, funcs[fn])
            last_value = max(history[key])[1]
            assert funcs[fn] == str(last_value), ("lost write", name, fn, funcs[fn])

    # c) Undo everything, newest batch first.
    async def _undo_all(url: str):
        return await undo_and_check(url, list(reversed(order)))

    with serve_http(demo_registry()) as url:
        status, rebuilt = asyncio.run(_undo_all(url))

    for name in files:
        assert (root / name).read_bytes() == original[name], name

    # d) Integrity: no stale files, and reindex matches the activation counts.
    assert status["stale"] == [], status["stale"]
    assert rebuilt["stale"] == [], rebuilt["stale"]
    for key in ("files", "symbols", "refs", "unresolved", "external"):
        assert rebuilt[key] == activation[key], (key, rebuilt[key], activation[key])
