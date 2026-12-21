"""Sliding-window rate limits (contract §9)."""

from __future__ import annotations

import math
import threading
from collections import deque
from collections.abc import Callable

from fastapi import Request

from .errors import HubError


def client_ip(request: Request) -> str:
    """The caller's address, in a form the caller cannot forge.

    The site is behind Cloudflare, which sets ``CF-Connecting-IP`` itself and
    overwrites any value the client sent. Without it, use the *last*
    ``X-Forwarded-For`` entry: Apache appends the address it saw, while earlier
    entries are whatever the client wrote. Last resort: the socket address.
    """
    cf = request.headers.get("cf-connecting-ip", "").strip()
    if cf:
        return cf
    forwarded = [part.strip() for part in request.headers.get("x-forwarded-for", "").split(",")]
    forwarded = [part for part in forwarded if part]
    if forwarded:
        return forwarded[-1]
    return request.client.host if request.client else ""


class RateLimiter:
    def __init__(self, limit: int, window: float, clock: Callable[[], float]) -> None:
        self.limit = limit
        self.window = window
        self.clock = clock
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def hit(self, key: str) -> None:
        """Count one request for ``key`` or raise ``429 rate_limited``."""
        now = self.clock()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                retry = max(1, math.ceil(hits[0] + self.window - now))
                raise HubError(
                    429,
                    "rate_limited",
                    "Too many requests; try again shortly.",
                    headers={"Retry-After": str(retry)},
                )
            hits.append(now)
            if len(self._hits) > 10_000:  # forget idle clients
                idle = [k for k, v in self._hits.items() if not v or now - v[-1] >= self.window]
                for stale in idle:
                    del self._hits[stale]
