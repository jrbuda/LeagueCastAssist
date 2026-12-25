"""Claims and resource routes (contract §6).

No ``from __future__ import annotations`` here: the ``Annotated`` dependencies
refer to closures, so annotations must be evaluated when the routes are defined.
"""

import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .claims import RENEW_EVERY, Actor, Claim, ClaimStore, for_server
from .discord_api import DiscordError
from .errors import HubError
from .feed import ResourceFeed
from .gate import Gate
from .ratelimit import RateLimiter
from .testers import TesterStore
from .tokens import TokenService, bearer

# LCA keeps one open. More are for a second PC, and for streams not yet seen to be gone.
STREAMS_PER_USER = 6


class OpenStreams:
    """Counts each user's open streams, until they end or their time is over."""

    def __init__(self, limit: int = STREAMS_PER_USER) -> None:
        self.limit = limit
        self._until: dict[str, dict[object, float]] = {}

    def add(self, user_id: str, until: float) -> object | None:
        now = time.monotonic()
        mine = {key: end for key, end in self._until.get(user_id, {}).items() if end > now}
        self._until[user_id] = mine
        if len(mine) >= self.limit:
            return None
        key = object()
        mine[key] = until
        return key

    async def counted(self, user_id: str, key: object, stream: AsyncIterator[str]):
        try:
            async for part in stream:
                yield part
        finally:
            mine = self._until.get(user_id, {})
            mine.pop(key, None)
            if not mine:
                self._until.pop(user_id, None)


class CreateBody(BaseModel):
    channel: str
    resources: list[str]


class ChangeBody(BaseModel):
    add: list[str] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)


class ForceBody(BaseModel):
    reason: str


def build_router(
    *,
    store: ClaimStore,
    testers: TesterStore,
    gate: Gate,
    tokens: TokenService,
    feed: ResourceFeed,
    limiter: RateLimiter,
    clock: Callable[[], float],
) -> APIRouter:
    router = APIRouter(prefix="/hub")
    streams = OpenStreams()

    def access(request: Request) -> dict[str, Any]:
        return tokens.verify(bearer(request))

    def actor_of(claims: dict[str, Any]) -> Actor:
        return Actor(
            user_id=str(claims["sub"]),
            name=str(claims.get("name", "")),
            scopes=tuple(claims.get("scopes", [])),
            server=claims["server"],
        )

    def claimer(request: Request) -> Actor:
        """Access token with ``hub:claim``, counted against the per-user limit."""
        actor = actor_of(access(request))
        limiter.hit(actor.user_id)
        if "hub:claim" not in actor.scopes:
            raise HubError(403, "not_permitted", "This needs the hub:claim scope.")
        scopes = testers.current_scopes(actor.server, actor.user_id, actor.scopes)
        return replace(actor, scopes=scopes)

    def reader(request: Request) -> dict[str, Any]:
        claims = access(request)
        scopes = claims.get("scopes", [])
        if "hub:claim" not in scopes and not any(s.endswith(":view") for s in scopes):
            raise HubError(403, "not_permitted", "This needs hub:claim or a :view scope.")
        return claims

    ClaimActor = Annotated[Actor, Depends(claimer)]
    Reader = Annotated[dict, Depends(reader)]

    def answer(claim: Claim, actor: Actor, status: int) -> JSONResponse:
        body = {
            "claim": claim.to_dict(),
            "claim_tokens": tokens.claim_tokens(claim.to_dict(), actor.scopes)
            if claim.resources and claim.ended_at is None
            else {},
            "renew_every_seconds": RENEW_EVERY,
        }
        return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})

    @router.get("/resources")
    def resources(claims: Reader) -> dict[str, Any]:
        return for_server(store.resources_doc(), claims["server"])

    @router.get("/resources/events")
    async def resource_events(request: Request, claims: Reader) -> StreamingResponse:
        # The stream ends when the access token does; the client reconnects with a new one.
        remaining = max(0.0, float(claims["exp"]) - clock())
        until = time.monotonic() + remaining
        key = streams.add(claims["sub"], until)
        if key is None:
            raise HubError(
                429, "rate_limited", "Too many open streams.", headers={"Retry-After": "5"}
            )
        stream = feed.stream(request.is_disconnected, until, clock, claims["server"])
        return StreamingResponse(
            streams.counted(claims["sub"], key, stream),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @router.post("/claims")
    def create(body: CreateBody, actor: ClaimActor) -> JSONResponse:
        claim = store.create(actor, body.channel, body.resources)
        return answer(claim, actor, 201)

    @router.post("/claims/{claim_id}/renew")
    def renew(claim_id: str, actor: ClaimActor) -> JSONResponse:
        return answer(store.renew(actor, claim_id), actor, 200)

    @router.post("/claims/{claim_id}/still-here")
    def still_here(claim_id: str, actor: ClaimActor) -> JSONResponse:
        return answer(store.answer(actor, claim_id), actor, 200)

    @router.patch("/claims/{claim_id}")
    def change(claim_id: str, body: ChangeBody, actor: ClaimActor) -> JSONResponse:
        return answer(store.change(actor, claim_id, body.add, body.remove), actor, 200)

    @router.delete("/claims/{claim_id}")
    def release(claim_id: str, actor: ClaimActor) -> dict[str, Any]:
        store.release(actor, claim_id)
        return {"ok": True}

    @router.post("/claims/{claim_id}/force-release")
    def force_release(claim_id: str, body: ForceBody, request: Request) -> dict[str, Any]:
        actor = actor_of(access(request))
        limiter.hit(actor.user_id)
        if "hub:admin" not in actor.scopes:
            raise HubError(403, "not_permitted", "This needs the hub:admin scope.")
        try:
            admin = gate.is_admin(actor.user_id)
        except DiscordError:
            raise HubError(502, "upstream_failed", "Discord did not answer the hub.") from None
        if not admin:
            raise HubError(403, "not_permitted", "You are no longer an admin.")
        reason = body.reason.strip()
        if not 3 <= len(reason) <= 200:
            raise HubError(400, "invalid_request", "Field 'reason' must be 3 to 200 characters.")
        store.force_release(actor, claim_id, reason)
        return {"ok": True}

    return router
