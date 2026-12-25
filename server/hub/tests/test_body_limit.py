"""A large body is refused before anything parses it."""

from __future__ import annotations

import asyncio

from app import feed as feed_module
from app.feed import ResourceFeed

URL = "/hub/auth/revoke"


def test_large_bodies_are_refused(client):
    big = b'{"refresh_token": "' + b"x" * 70_000 + b'"}'
    answer = client.post(URL, content=big)
    assert answer.status_code == 413 and answer.json()["error"] == "invalid_request"

    def in_pieces():  # sent without a length
        for _ in range(100):
            yield b"[" * 1000

    assert client.post(URL, content=in_pieces()).status_code == 413
    assert client.post(URL, json={"refresh_token": "x" * 1000}).json() == {"ok": True}


def test_an_old_document_is_not_sent_as_new(monkeypatch):
    monkeypatch.setattr(feed_module, "STALE_AFTER", 0.3)
    monkeypatch.setattr(feed_module, "KEEPALIVE_EVERY", 0.0)
    monkeypatch.setattr(feed_module, "STREAM_TICK", 0.05)
    feed = ResourceFeed(lambda: {"resources": []})
    feed.refresh()

    async def gone() -> bool:
        return False

    async def count() -> int:
        until = feed_module.time.monotonic() + 1
        return len([x async for x in feed.stream(gone, until, lambda: 0)])

    assert 2 <= asyncio.run(count()) <= 8
