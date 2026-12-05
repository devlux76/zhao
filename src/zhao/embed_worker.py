"""Keeps a repo's vectors current in the background (docs/specs/vector-trail.md section 4)."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from zhao import embed_index, embedder, store


class EmbedWorker:
    """One daemon thread that runs ``embed_index.sync`` each time it is poked."""

    def __init__(
        self,
        s: store.GraphStore,
        root: Path,
        client: embedder.Embedder,
        close_timeout: float = 30.0,
    ) -> None:
        self.client = client
        self._s = s
        self._root = root
        self._close_timeout = close_timeout
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._lock = threading.Lock()
        self._pending = False
        self._running = False
        self._exited = False
        self._abandoned = False
        self._last: dict[str, Any] | None = None
        self._at: float | None = None
        self._thread = threading.Thread(target=self._loop, name="zhao-embed", daemon=True)
        self._thread.start()

    def poke(self) -> None:
        """Request a sync; pokes that arrive before it starts coalesce into one run."""
        with self._lock:
            self._pending = True
            self._idle.clear()
        self._wake.set()

    def wait_idle(self, timeout: float) -> bool:
        """True once no sync is pending or running."""
        return self._idle.wait(timeout)

    def state(self) -> dict[str, Any]:
        with self._lock:
            return {"running": self._running, "last": self._last, "at": self._at}

    def close(self) -> bool:
        """Stop the worker; True once its thread has exited.

        If the thread is still in a document call after the join timeout, it keeps the store
        open and closes it itself on exit, so the store is never closed under a live worker.
        """
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout=self._close_timeout)
        with self._lock:
            if self._exited:
                return True
            self._abandoned = True
            return False

    def _loop(self) -> None:
        try:
            while True:
                self._wake.wait()
                if self._stop.is_set():
                    return
                with self._lock:
                    self._wake.clear()
                    self._pending = False
                    self._running = True
                outcome = _run_sync(self._s, self._root, self.client, self._stop)
                with self._lock:
                    self._running = False
                    self._last = outcome
                    self._at = time.time()
                    if not self._pending:
                        self._idle.set()
        finally:
            with self._lock:
                self._exited = True
                abandoned = self._abandoned
            if abandoned:
                store.close_store(self._s)


def _run_sync(
    s: store.GraphStore, root: Path, client: embedder.Embedder, stop: threading.Event
) -> dict[str, Any]:
    try:
        return {"result": embed_index.sync(s, root, client, stop=stop)}
    except embedder.EmbeddingError as exc:
        return {"error": {"code": exc.code, "message": str(exc)}}
    except Exception as exc:  # the worker thread must survive any sync failure
        return {"error": {"code": "embedding_failed", "message": str(exc)}}
