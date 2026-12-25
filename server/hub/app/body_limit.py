"""Refuse large request bodies before anything reads them.

FastAPI parses a body before a route can check who sent it, so without a limit anybody
could fill the server's memory without signing in.
"""

from __future__ import annotations

from typing import Any

from .errors import error_response

MAX_BODY = 64 * 1024


class BodyLimit:
    def __init__(self, app: Any, limit: int = MAX_BODY) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        # Counted while it arrives: the length in the header is only what the sender says.
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return  # the caller left
            body += message.get("body", b"")
            if len(body) > self.limit:
                answer = error_response(413, "invalid_request", "The request is too large.")
                await answer(scope, receive, send)
                return
            if not message.get("more_body"):
                break

        sent = False

        async def replay() -> dict[str, Any]:
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)
