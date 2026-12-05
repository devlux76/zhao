"""Parallel embedding batches in zhao.embed_index (docs/specs/vector-trail.md section 4)."""

from __future__ import annotations

import threading
import time

from tests.core.test_embed_index import index
from tests.core.test_embedder import unit
from zhao import embed_index, embedder, store, vectors

CONTRACT = embedder.CONTRACT


def make_repo(tmp_path, names: list[str]):
    s, _ = store.open_store(tmp_path / "g")
    root = tmp_path / "repo"
    root.mkdir()
    source = b"".join(
        f"function {name}() {{ return {i} }}\n".encode() for i, name in enumerate(names)
    )
    index(s, root, source, names)
    return s, root


def expected_texts(s, root) -> dict[int, str]:
    texts, _, _ = embed_index.wanted(s, root)
    return {sid: text for sid, (_title, text) in texts.items()}


class OverlapClient:
    """Deterministic vectors, while recording the high-water mark of concurrent calls."""

    def __init__(self, expected: int) -> None:
        self.expected = expected
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.in_flight = 0
        self.high_water = 0
        self.calls: list[list[tuple[str, str]]] = []
        self._first = True

    def documents(self, items: list[tuple[str, str]]) -> list[list[float]]:
        with self.condition:
            self.calls.append(list(items))
            self.in_flight += 1
            self.high_water = max(self.high_water, self.in_flight)
            first, self._first = self._first, False
            self.condition.notify_all()
            if first:
                # The first call only needs to wait for the pool to be full; later
                # calls do not wait, so a short tail does not stall the test.
                deadline = time.monotonic() + 2
                while self.high_water < self.expected:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self.condition.wait(remaining)
        time.sleep(0.02)
        with self.condition:
            self.in_flight -= 1
            self.condition.notify_all()
        return [unit(text) for _title, text in items]


def test_at_most_n_calls_are_in_flight(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(embed_index.CONCURRENCY_ENV, "3")
    monkeypatch.setenv(embed_index.BATCH_ENV, "1")
    names = [f"f{i}" for i in range(7)]
    s, root = make_repo(tmp_path, names)
    client = OverlapClient(expected=3)

    result = embed_index.sync(s, root, client)  # type: ignore[arg-type]

    assert client.high_water == 3
    assert len(client.calls) == 7
    assert result["embedded"] == 7


class OutOfOrderClient:
    """Blocks each batch until the test releases it, so completions arrive reordered."""

    def __init__(self, names: list[str]) -> None:
        self.started = {name: threading.Event() for name in names}
        self.release = {name: threading.Event() for name in names}
        self.sent: list[str] = []
        self.lock = threading.Lock()

    def documents(self, items: list[tuple[str, str]]) -> list[list[float]]:
        (title, text) = items[0]
        name = title.rsplit(":", 1)[-1]
        with self.lock:
            self.sent.append(text)
        self.started[name].set()
        assert self.release[name].wait(10)
        return [unit(text)]


def test_out_of_order_completions_keep_each_definition_with_its_vector(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv(embed_index.CONCURRENCY_ENV, "4")
    monkeypatch.setenv(embed_index.BATCH_ENV, "1")
    names = ["a", "b", "c", "d"]
    s, root = make_repo(tmp_path, names)
    client = OutOfOrderClient(names)
    outcomes: list[dict[str, int]] = []

    thread = threading.Thread(target=lambda: outcomes.append(embed_index.sync(s, root, client)))
    thread.start()
    try:
        for name in names:
            assert client.started[name].wait(10), name
        for name in ["d", "b", "a", "c"]:
            client.release[name].set()
        thread.join(20)
        assert not thread.is_alive()
    finally:
        for event in client.release.values():
            event.set()
        thread.join(20)

    texts = expected_texts(s, root)
    assert outcomes[0]["embedded"] == 4
    assert sorted(client.sent) == sorted(texts.values())
    for sid, text in texts.items():
        assert vectors.nearest(s, CONTRACT, unit(text), 1)[0][0] == sid
    assert vectors.counts(s, CONTRACT) == {"total": 4, "embedded": 4}


class GatedClient:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.calls = 0
        self.release = threading.Event()

    def documents(self, items: list[tuple[str, str]]) -> list[list[float]]:
        with self.condition:
            self.calls += 1
            self.condition.notify_all()
        assert self.release.wait(10)
        return [unit(text) for _title, text in items]


def test_stop_discards_in_flight_results_and_never_submits_pending(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv(embed_index.CONCURRENCY_ENV, "2")
    monkeypatch.setenv(embed_index.BATCH_ENV, "1")
    names = [f"f{i}" for i in range(5)]
    s, root = make_repo(tmp_path, names)
    client = GatedClient()
    stop = threading.Event()
    outcomes: list[dict[str, int]] = []

    thread = threading.Thread(
        target=lambda: outcomes.append(embed_index.sync(s, root, client, stop=stop))
    )
    thread.start()
    with client.condition:
        deadline = time.monotonic() + 10
        while client.calls < 2:
            remaining = deadline - time.monotonic()
            assert remaining > 0, "sync never filled the queue"
            client.condition.wait(remaining)
    stop.set()
    client.release.set()
    thread.join(20)

    assert not thread.is_alive()
    assert client.calls == 2  # the three pending batches were never submitted
    assert outcomes[0]["embedded"] == 0
    assert vectors.counts(s, CONTRACT) == {"total": 5, "embedded": 0}


class FailingClient:
    """All batches overlap; one raises, the others return a vector."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.started: set[str] = set()
        self.failed = threading.Event()
        self.release = threading.Event()

    def documents(self, items: list[tuple[str, str]]) -> list[list[float]]:
        (title, text) = items[0]
        name = title.rsplit(":", 1)[-1]
        with self.condition:
            self.started.add(name)
            self.condition.notify_all()
            deadline = time.monotonic() + 10
            while len(self.started) < 3:
                remaining = deadline - time.monotonic()
                assert remaining > 0, "the pool never started all three batches"
                self.condition.wait(remaining)
        if name == "b":
            self.failed.set()
            raise embedder.EmbeddingError("embedding_unavailable", "b failed")
        assert self.release.wait(10)
        return [unit(text)]


def test_a_failing_batch_keeps_the_other_batches_vectors(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(embed_index.CONCURRENCY_ENV, "3")
    monkeypatch.setenv(embed_index.BATCH_ENV, "1")
    names = ["a", "b", "c"]
    s, root = make_repo(tmp_path, names)
    client = FailingClient()
    errors: list[BaseException] = []

    def run() -> None:
        try:
            embed_index.sync(s, root, client)
        except BaseException as exc:  # noqa: BLE001 - the test inspects it below
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    assert client.failed.wait(10)
    client.release.set()
    thread.join(20)

    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], embedder.EmbeddingError)
    texts = expected_texts(s, root)
    by_name = {
        name: sid
        for sid, text in texts.items()
        for name in names
        if f"function {name}()" in text
    }
    assert set(by_name) == set(names)
    assert vectors.counts(s, CONTRACT) == {"total": 3, "embedded": 2}
    stored = {
        int(row[0])
        for row in store.rows(s, "MATCH (e:Embedding) RETURN e.symbol_id")
    }
    assert stored == {by_name["a"], by_name["c"]}
    for name in ("a", "c"):
        sid = by_name[name]
        assert vectors.nearest(s, CONTRACT, unit(texts[sid]), 1)[0][0] == sid


class RecordingClient:
    def __init__(self) -> None:
        self.batch_sizes: list[int] = []

    def documents(self, items: list[tuple[str, str]]) -> list[list[float]]:
        self.batch_sizes.append(len(items))
        return [unit(text) for _title, text in items]


def test_embed_batch_env_overrides_the_batch_size(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(embed_index.CONCURRENCY_ENV, "2")
    monkeypatch.setenv(embed_index.BATCH_ENV, "2")
    s, root = make_repo(tmp_path, [f"f{i}" for i in range(5)])
    client = RecordingClient()

    result = embed_index.sync(s, root, client)  # type: ignore[arg-type]

    assert sorted(client.batch_sizes) == [1, 2, 2]
    assert result["embedded"] == 5


def test_non_positive_env_values_fall_back(monkeypatch) -> None:
    monkeypatch.setattr(embed_index.os, "cpu_count", lambda: 8)
    monkeypatch.setenv(embed_index.CONCURRENCY_ENV, "0")
    monkeypatch.setenv(embed_index.BATCH_ENV, "nope")
    assert embed_index.concurrency() == 7
    assert embed_index.batch_size(5) == 5

    monkeypatch.setenv(embed_index.CONCURRENCY_ENV, "4")
    monkeypatch.setenv(embed_index.BATCH_ENV, "7")
    assert embed_index.concurrency() == 4
    assert embed_index.batch_size() == 7

    monkeypatch.delenv(embed_index.CONCURRENCY_ENV, raising=False)
    monkeypatch.setattr(embed_index.os, "cpu_count", lambda: 1)
    assert embed_index.concurrency() == 1