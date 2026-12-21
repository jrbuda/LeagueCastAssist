"""The resource document as Server-Sent Events (contract §6.2).

One background task recomputes the document every 2 s, and at once after every
claim write (``poke``). Each open stream sends it on connect, whenever it
changes, and every 15 s as a keep-alive.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

log = logging.getLogger("lca.hub")

RECOMPUTE_EVERY = 2.0
KEEPALIVE_EVERY = 15.0
STREAM_TICK = 0.25


class ResourceFeed:
    def __init__(self, compute: Callable[[], dict[str, Any]]) -> None:
        self.compute = compute
        self.doc: dict[str, Any] | None = None
        self.version = 0
        self._poked = threading.Event()
        self._stopping = False

    def _comparable(self, doc: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in doc.items() if k != "server_time"}

    def refresh(self) -> None:
        doc = self.compute()
        if self.doc is None or self._comparable(doc) != self._comparable(self.doc):
            self.version += 1
        self.doc = doc

    def poke(self) -> None:
        """Ask for a recompute now; safe to call from any thread."""
        self._poked.set()

    async def run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.refresh)
            except Exception:
                log.exception("resource feed refresh failed")
            await asyncio.to_thread(self._poked.wait, RECOMPUTE_EVERY)
            self._poked.clear()
            if self._stopping:
                return

    def stop(self) -> None:
        """Let ``run`` return after its current step (call before closing the database)."""
        self._stopping = True
        self._poked.set()

    async def stream(
        self,
        is_disconnected: Callable[[], Any],
        until: float,
        server_time: Callable[[], float],
    ) -> AsyncIterator[str]:
        """SSE frames until the client leaves or ``until`` (monotonic) passes."""
        sent_version = -1
        sent_at = 0.0
        while time.monotonic() < until:
            if await is_disconnected():
                return
            now = time.monotonic()
            if self.doc is not None and (
                self.version != sent_version or now - sent_at >= KEEPALIVE_EVERY
            ):
                doc = dict(self.doc, server_time=int(server_time()))
                sent_version, sent_at = self.version, now
                yield f"event: resources\ndata: {json.dumps(doc, separators=(',', ':'))}\n\n"
            await asyncio.sleep(STREAM_TICK)
