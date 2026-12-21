"""Service API: the web panels act for their signed-in users (contract §8).

No ``from __future__ import annotations`` here, for the reason in ``claims_api``.
"""

import logging
import re
import time
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute

from .audit import AuditLog
from .claims import RENEW_EVERY, Actor, Claim, ClaimStore
from .claims_api import ChangeBody, CreateBody
from .discord_api import DiscordError
from .errors import HubError
from .feed import ResourceFeed
from .gate import Gate, GateRefused
from .ratelimit import RateLimiter
from .services import ServiceStore

log = logging.getLogger("lca.hub")

DISCORD_ID_RE = re.compile(r"[0-9]{15,21}")
# A stream is cut after this long, so a disabled service cannot keep one open.
STREAM_SECONDS = 10 * 60


def build_router(
    *,
    store: ClaimStore,
    services: ServiceStore,
    gate: Gate,
    feed: ResourceFeed,
    audit_log: AuditLog,
    limiter: RateLimiter,
    clock: Callable[[], float],
) -> APIRouter:
    class AuditedRoute(APIRoute):
        """Audit every authenticated call, whatever its outcome."""

        def get_route_handler(self) -> Callable:
            handler = super().get_route_handler()

            async def audited(request: Request) -> Response:
                result = "internal_error"
                try:
                    response = await handler(request)
                    result = "ok"
                    return response
                except HubError as exc:
                    result = exc.code
                    raise
                except RequestValidationError:
                    result = "invalid_request"
                    raise
                finally:
                    service = getattr(request.state, "service", None)
                    if service is not None:
                        audit_log.write(
                            actor_id=getattr(request.state, "user_id", ""),
                            actor_name=getattr(request.state, "user_name", ""),
                            via=service,
                            claim_id=request.path_params.get("claim_id", ""),
                            channel="",
                            action="svc.request",
                            target=f"{request.method} {request.url.path}",
                            result=result,
                            detail="",
                        )

            return audited

    def service(request: Request) -> str:
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        service_id, _, secret = value.strip().partition(":")
        if scheme.lower() != "service" or not services.verify(service_id, secret):
            raise HubError(401, "token_invalid", "The service credential is not valid.")
        request.state.service = service_id
        limiter.hit(service_id)
        return service_id

    def on_behalf_of(request: Request, _service: Annotated[str, Depends(service)]) -> str:
        user_id = request.headers.get("x-on-behalf-of", "").strip()
        if not DISCORD_ID_RE.fullmatch(user_id):
            raise HubError(
                400, "invalid_request", "Header 'X-On-Behalf-Of' must be a Discord user id."
            )
        request.state.user_id = user_id
        return user_id

    def resolve(user_id: str) -> dict[str, Any]:
        """The user's tier and scopes, by the same gate and cache as sign-in."""
        try:
            access = gate.check(user_id)
        except GateRefused:
            return {"id": user_id, "name": gate.name_of(user_id), "tier": "none", "scopes": []}
        except DiscordError as exc:
            log.warning("gate lookup failed: %s", exc)
            raise HubError(502, "upstream_failed", "Discord did not answer the hub.") from None
        return {
            "id": user_id,
            "name": gate.name_of(user_id),
            "tier": access.tier,
            "scopes": list(access.scopes),
        }

    def claimer(request: Request, user_id: Annotated[str, Depends(on_behalf_of)]) -> Actor:
        user = resolve(user_id)
        request.state.user_name = user["name"]
        if "hub:claim" not in user["scopes"]:
            raise HubError(403, "not_permitted", "This needs the hub:claim scope.")
        return Actor(
            user_id=user_id,
            name=user["name"] or user_id,
            scopes=tuple(user["scopes"]),
            via=request.state.service,
        )

    Service = Annotated[str, Depends(service)]
    OnBehalfOf = Annotated[str, Depends(on_behalf_of)]
    ClaimActor = Annotated[Actor, Depends(claimer)]

    router = APIRouter(prefix="/hub/svc", route_class=AuditedRoute)

    def answer(claim: Claim, status: int) -> JSONResponse:
        # No claim_tokens: the panel enforces claims itself.
        body = {"claim": claim.to_dict(), "renew_every_seconds": RENEW_EVERY}
        return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})

    @router.get("/user/{discord_id}")
    def user(discord_id: str, _user_id: OnBehalfOf) -> dict[str, Any]:
        if not DISCORD_ID_RE.fullmatch(discord_id):
            raise HubError(400, "invalid_request", "Field 'discord_id' must be a Discord user id.")
        return resolve(discord_id)

    @router.get("/resources")
    def resources(_service: Service) -> dict[str, Any]:
        return store.resources_doc()

    @router.get("/resources/events")
    def resource_events(request: Request, _service: Service) -> StreamingResponse:
        return StreamingResponse(
            feed.stream(request.is_disconnected, time.monotonic() + STREAM_SECONDS, clock),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @router.post("/claims")
    def create(body: CreateBody, actor: ClaimActor) -> JSONResponse:
        return answer(store.create(actor, body.channel, body.resources), 201)

    @router.post("/claims/{claim_id}/renew")
    def renew(claim_id: str, actor: ClaimActor) -> JSONResponse:
        return answer(store.renew(actor, claim_id), 200)

    @router.patch("/claims/{claim_id}")
    def change(claim_id: str, body: ChangeBody, actor: ClaimActor) -> JSONResponse:
        return answer(store.change(actor, claim_id, body.add, body.remove), 200)

    @router.delete("/claims/{claim_id}")
    def release(claim_id: str, request: Request, user_id: OnBehalfOf) -> dict[str, Any]:
        # No gate: giving a claim up must work even when Discord is down.
        store.release(
            Actor(
                user_id=user_id, name=gate.name_of(user_id), scopes=(), via=request.state.service
            ),
            claim_id,
        )
        return {"ok": True}

    return router
