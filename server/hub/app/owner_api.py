"""Owner routes: testers on the test servers (contract §4.4). Superadmins only.

No ``from __future__ import annotations`` here, for the reason in ``claims_api``.
"""

import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, StrictBool, StrictFloat, StrictInt

from .audit import AuditLog
from .claims import Actor, ClaimStore
from .config import Settings
from .directory import Directory
from .errors import HubError
from .power import MAX_HOLD_HOURS, Power
from .testers import TesterStore, tester_scopes
from .tokens import TokenService, bearer

DISCORD_ID_RE = re.compile(r"[0-9]{15,21}")
STATE = {None: "none", False: "tester", True: "tester+shared"}


class TesterBody(BaseModel):
    shared: StrictBool


class HoldBody(BaseModel):
    hours: StrictInt | StrictFloat


def build_router(
    *,
    settings: Settings,
    testers: TesterStore,
    claims: ClaimStore,
    power: Power,
    tokens: TokenService,
    directory: Directory,
    audit_log: AuditLog,
) -> APIRouter:
    def superadmin(request: Request) -> Actor:
        # By the hub's own list, not by a scope: an admin of The Archives has every scope.
        token = tokens.verify(bearer(request))
        if token["sub"] not in settings.superadmins:
            raise HubError(403, "not_permitted", "You may not do this.")
        return Actor(
            user_id=token["sub"],
            name=str(token.get("name", "")),
            scopes=tuple(token.get("scopes", [])),
            server=token["server"],
        )

    Owner = Annotated[Actor, Depends(superadmin)]
    router = APIRouter(prefix="/hub/owner", dependencies=[Depends(superadmin)])

    @router.put("/power/hold")
    def hold(body: HoldBody, owner: Owner) -> dict[str, Any]:
        if not 0 <= body.hours <= MAX_HOLD_HOURS:
            raise HubError(400, "invalid_request", f"Field 'hours' must be 0 to {MAX_HOLD_HOURS}.")
        if power.mode == "off":
            raise HubError(409, "service_busy", "The hub does not switch the machines here.")
        return {"ok": True, "held_until": power.hold(owner, body.hours)}

    def check_target(server_id: str, user_id: str) -> None:
        if server_id not in settings.test_servers:
            raise HubError(404, "not_found", "No such test server.")
        if not DISCORD_ID_RE.fullmatch(user_id):
            raise HubError(400, "invalid_request", "Field 'user_id' must be a Discord id.")
        if user_id in settings.superadmins:
            raise HubError(400, "invalid_request", "A superadmin already has every server.")

    def changed(
        actor: Actor, server_id: str, user_id: str, old: bool | None, new: bool | None
    ) -> dict[str, Any]:
        if old != new:
            audit_log.write(
                actor_id=actor.user_id,
                actor_name=actor.name,
                via="lca",
                claim_id="",
                server=server_id,
                channel="",
                action="testers.change",
                target=f"user:{user_id}",
                result="ok",
                detail=f"{STATE[old]} -> {STATE[new]}",
            )
        allowed = () if new is None else tester_scopes(new)
        claims.end_without_access(actor, server_id, user_id, allowed)
        return {"ok": True}

    @router.get("/testers")
    def list_testers() -> dict[str, Any]:
        servers = []
        for server in settings.test_servers:
            rows = testers.list(server)
            names = directory.user_names([user_id for user_id, _ in rows], server)
            servers.append(
                {
                    "id": server,
                    "name": directory.server_name(server),
                    "testers": [
                        {"id": user_id, "name": names[user_id], "shared": shared}
                        for user_id, shared in rows
                    ],
                }
            )
        return {"servers": servers}

    @router.put("/testers/{server_id}/{user_id}")
    def put_tester(server_id: str, user_id: str, body: TesterBody, actor: Owner) -> dict[str, Any]:
        check_target(server_id, user_id)
        old = testers.set(server_id, user_id, body.shared)
        return changed(actor, server_id, user_id, old, body.shared)

    @router.delete("/testers/{server_id}/{user_id}")
    def delete_tester(server_id: str, user_id: str, actor: Owner) -> dict[str, Any]:
        check_target(server_id, user_id)
        return changed(actor, server_id, user_id, testers.remove(server_id, user_id), None)

    return router
