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
from .config import Settings
from .directory import Directory
from .discord_api import DiscordError
from .errors import HubError
from .feed import ResourceFeed
from .gate import AccessList, Gate, GateRefused
from .ratelimit import RateLimiter
from .services import ServiceStore

log = logging.getLogger("lca.hub")

DISCORD_ID_RE = re.compile(r"[0-9]{15,21}")
# A stream is cut after this long, so a disabled service cannot keep one open.
STREAM_SECONDS = 10 * 60


class ServiceCreateBody(CreateBody):
    server: str | None = None  # The Archives when missing


def build_router(
    *,
    settings: Settings,
    store: ClaimStore,
    services: ServiceStore,
    gate: Gate,
    directory: Directory,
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
                            server=getattr(request.state, "server", ""),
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

    def accesses(user_id: str, *, signed_in: bool) -> AccessList | None:
        """What the user may use, by the same gate and cache as sign-in."""
        try:
            return gate.accesses(user_id, signed_in=signed_in)
        except GateRefused:
            return None
        except DiscordError as exc:
            log.warning("gate lookup failed: %s", exc)
            raise HubError(502, "upstream_failed", "Discord did not answer the hub.") from None

    def claimer(request: Request, user_id: str, server: str, *, holding: bool = False) -> Actor:
        """The user acting on ``server``, with what they may do there right now."""
        request.state.server = server
        found = accesses(user_id, signed_in=holding)
        request.state.user_name = gate.name_of(user_id)
        if found is not None and server in found.unknown:
            raise HubError(502, "upstream_failed", "Discord did not answer the hub.")
        access = None if found is None else found.on(server)
        if access is None or "hub:claim" not in access.scopes:
            raise HubError(403, "not_permitted", "This needs the hub:claim scope.")
        return Actor(
            user_id=user_id,
            name=request.state.user_name or user_id,
            scopes=access.scopes,
            server=server,
            via=request.state.service,
        )

    Service = Annotated[str, Depends(service)]
    OnBehalfOf = Annotated[str, Depends(on_behalf_of)]

    router = APIRouter(prefix="/hub/svc", route_class=AuditedRoute)

    def answer(claim: Claim, status: int) -> JSONResponse:
        # No claim_tokens: the panel enforces claims itself.
        body = {"claim": claim.to_dict(), "renew_every_seconds": RENEW_EVERY}
        return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})

    @router.get("/user/{discord_id}")
    def user(discord_id: str, _user_id: OnBehalfOf) -> dict[str, Any]:
        if not DISCORD_ID_RE.fullmatch(discord_id):
            raise HubError(400, "invalid_request", "Field 'discord_id' must be a Discord user id.")
        found = accesses(discord_id, signed_in=True)
        home = None if found is None else found.on(settings.discord_guild_id)
        return {
            "id": discord_id,
            "name": gate.name_of(discord_id),
            "tier": "none" if home is None else home.tier,
            "scopes": [] if home is None else list(home.scopes),
            "servers": [
                {
                    "id": access.server,
                    "name": directory.server_name(access.server),
                    "tier": access.tier,
                    "scopes": list(access.scopes),
                }
                for access in (() if found is None else found.servers)
            ],
        }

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
    def create(body: ServiceCreateBody, request: Request, user_id: OnBehalfOf) -> JSONResponse:
        actor = claimer(request, user_id, body.server or settings.discord_guild_id)
        return answer(store.create(actor, body.channel, body.resources), 201)

    # From here on the claim itself says which server the call is about.

    @router.post("/claims/{claim_id}/renew")
    def renew(claim_id: str, request: Request, user_id: OnBehalfOf) -> JSONResponse:
        actor = claimer(request, user_id, store.server_of(claim_id), holding=True)
        return answer(store.renew(actor, claim_id), 200)

    @router.post("/claims/{claim_id}/still-here")
    def still_here(claim_id: str, request: Request, user_id: OnBehalfOf) -> JSONResponse:
        actor = claimer(request, user_id, store.server_of(claim_id), holding=True)
        return answer(store.answer(actor, claim_id), 200)

    @router.patch("/claims/{claim_id}")
    def change(
        claim_id: str, body: ChangeBody, request: Request, user_id: OnBehalfOf
    ) -> JSONResponse:
        actor = claimer(request, user_id, store.server_of(claim_id))
        return answer(store.change(actor, claim_id, body.add, body.remove), 200)

    @router.delete("/claims/{claim_id}")
    def release(claim_id: str, request: Request, user_id: OnBehalfOf) -> dict[str, Any]:
        # No gate: giving a claim up must work even when Discord is down.
        request.state.server = store.server_of(claim_id)
        actor = Actor(
            user_id=user_id,
            name=gate.name_of(user_id),
            scopes=(),
            server=request.state.server,
            via=request.state.service,
        )
        store.release(actor, claim_id)
        return {"ok": True}

    return router
