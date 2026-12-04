"""Guard tests for HTTP concurrency correctness (#199).

These pin race-safety properties that must hold today and must keep holding after the
per-repo lock is removed. None of them is xfail.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

from tests.core.concurrency_harness import call, client, demo_registry, demo_repo, serve_http


def test_same_symbol_race_exactly_one_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))
    root = demo_repo(tmp_path)

    async def race(url: str, rnd: int) -> None:
        winner = f"return {1000 + rnd}"
        loser = f"return {2000 + rnd}"
        async with contextlib.AsyncExitStack() as stack:
            a = await stack.enter_async_context(client(url, root))
            b = await stack.enter_async_context(client(url, root))
            _, ins_a = await call(a, "inspect", path="m0.demo", name_path="f2")
            _, ins_b = await call(b, "inspect", path="m0.demo", name_path="f2")
            rev = ins_a["revision"]
            assert ins_b["revision"] == rev
            (err_a, body_a), (err_b, body_b) = await asyncio.gather(
                call(a, "replace_body", path="m0.demo", name_path="f2", code=winner, revision=rev, apply=True),
                call(b, "replace_body", path="m0.demo", name_path="f2", code=loser, revision=rev, apply=True),
            )
        results = [(err_a, body_a, winner), (err_b, body_b, loser)]
        won = [r for r in results if not r[0]]
        lost = [r for r in results if r[0]]
        assert len(won) == 1 and len(lost) == 1, results
        _, body_won, winner_code = won[0]
        _, body_lost, loser_code = lost[0]
        assert body_won["applied"] is True, body_won
        assert body_lost["applied"] is False, body_lost
        assert body_lost["error"]["code"] == "stale_revision", body_lost
        text = (root / "m0.demo").read_text(encoding="utf-8")
        assert text.endswith(f"def f2():\n    {winner_code}\n"), text
        assert loser_code not in text, text

    with serve_http(demo_registry()) as url:
        for rnd in range(5):
            asyncio.run(race(url, rnd))




def test_multi_file_batch_is_never_seen_half_applied(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))
    root = demo_repo(tmp_path, n_files=2)
    edits = [
        {"op": "replace_body", "path": f"m{i}.demo", "name_path": "f2", "code": "return call(f0)"}
        for i in (0, 1)
    ]
    both = frozenset({("m0.demo", "f2"), ("m1.demo", "f2")})

    def f2_callers(hits: list) -> frozenset[tuple[str, str]]:
        return frozenset((h["file"], h["in_symbol"]) for h in hits if h["in_symbol"] == "f2")

    async def writer(url: str, started: asyncio.Event, done: asyncio.Event) -> tuple[bool, object]:
        try:
            async with client(url, root) as sess:
                await asyncio.wait_for(started.wait(), 10)
                return await call(sess, "apply_batch", edits=edits, apply=True)
        finally:
            done.set()

    async def reader(url: str, started: asyncio.Event, done: asyncio.Event) -> tuple[list, frozenset]:
        seen: list[frozenset[tuple[str, str]]] = []
        async with client(url, root) as sess:
            while not (done.is_set() and len(seen) >= 20):
                err, hits = await call(sess, "uses", name_path="f0")
                assert not err, hits
                seen.append(f2_callers(hits))
                started.set()
            # One more poll, started after the writer has finished.
            _, hits = await call(sess, "uses", name_path="f0")
            return seen, f2_callers(hits)

    async def scenario(url: str) -> list:
        started, done = asyncio.Event(), asyncio.Event()
        return await asyncio.gather(
            writer(url, started, done), *(reader(url, started, done) for _ in range(4)),
        )

    with serve_http(demo_registry()) as url:
        (werr, wbody), *readers = asyncio.run(scenario(url))
    assert not werr, wbody
    assert wbody["applied"] is True, wbody
    assert len(readers) == 4
    for seen, final in readers:
        assert len(seen) >= 20, len(seen)
        for obs in seen:
            assert obs in (frozenset(), both), sorted(obs)
        assert final == both, sorted(final)




def test_concurrent_disjoint_writes_all_land(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))
    root = demo_repo(tmp_path, n_files=8)

    async def write_one(url: str, i: int) -> tuple[bool, object]:
        async with client(url, root) as sess:
            return await call(sess, "replace_body", path=f"m{i}.demo", name_path="f2", code=f"return {i}", apply=True)

    async def scenario(url: str) -> tuple[list, tuple[bool, object]]:
        writes = await asyncio.gather(*(write_one(url, i) for i in range(8)))
        async with client(url, root) as sess:
            status = await call(sess, "status")
        return list(writes), status

    with serve_http(demo_registry()) as url:
        writes, (serr, sbody) = asyncio.run(scenario(url))
    for err, body in writes:
        assert not err, body
        assert body["applied"] is True, body
    for i in range(8):
        text = (root / f"m{i}.demo").read_text(encoding="utf-8")
        assert text.endswith(f"def f2():\n    return {i}\n"), text
    assert not serr, sbody
    assert sbody["stale"] == [], sbody
