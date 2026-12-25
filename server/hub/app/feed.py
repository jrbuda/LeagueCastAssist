"""The resource document as Server-Sent Events (contract §6.2).

One background task recomputes the document every 2 s, and at once after every
claim write (``poke``). Each open stream sends it on connect, whenever it
changes, and every 2 s as a keep-alive.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

from .claims import for_server

log = logging.getLogger("lca.hub")

RECOMPUTE_EVERY = 2.0
# The web panels refuse to act on a copy older than 5 s (contract §8).
KEEPALIVE_EVERY = 2.0
STREAM_TICK = 0.25
# A document that could not be renewed for this long is not sent again: whoever reads it
# would take the time it was sent for the time it was true.
STALE_AFTER = 5.0


class ResourceFeed:
    def __init__(self, compute: Callable[[], dict[str, Any]]) -> None:
        self.compute = compute
        self.doc: dict[str, Any] | None = None
        self.refreshed_at = 0.0
        self._poked = threading.Event()
        self._stopping = False

    def _comparable(self, doc: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in doc.items() if k != "server_time"}

    def refresh(self) -> None:
        started = time.monotonic()
        self.doc = self.compute()
        self.refreshed_at = started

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
        server: str | None = None,
    ) -> AsyncIterator[str]:
        """SSE frames until the client leaves or ``until`` (monotonic) passes.

        With ``server``, only what a user of that Discord server may see, and no event
        when only another server changed.
        """
        sent: dict[str, Any] | None = None
        sent_at = 0.0
        while time.monotonic() < until:
            if await is_disconnected():
                return
            now = time.monotonic()
            if self.doc is not None and now - self.refreshed_at < STALE_AFTER:
                doc = self.doc if server is None else for_server(self.doc, server)
                state = self._comparable(doc)
                if state != sent or now - sent_at >= KEEPALIVE_EVERY:
                    sent, sent_at = state, now
                    doc = dict(doc, server_time=int(server_time()))
                    yield f"event: resources\ndata: {json.dumps(doc, separators=(',', ':'))}\n\n"
            await asyncio.sleep(STREAM_TICK)
