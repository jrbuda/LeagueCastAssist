"""Admin routes: tiers, grants, guild roles and live claims (contract §4.3).

No ``from __future__ import annotations`` here, for the reason in ``claims_api``.
"""

import logging
import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from .audit import AuditLog
from .claims import ClaimStore
from .config import Settings
from .directory import Directory
from .discord_api import DiscordError
from .errors import HubError
from .gate import Gate
from .grants import GrantStore, describe, in_order
from .permissions import GRANTABLE_SCOPES, TIERS
from .tiers import TierStore
from .tokens import TokenService, bearer

log = logging.getLogger("lca.hub")

DISCORD_ID_RE = re.compile(r"[0-9]{15,21}")


class TierBody(BaseModel):
    tier: str


class GrantBody(BaseModel):
    scopes: list[str]


def build_router(
    *,
    settings: Settings,
    tiers: TierStore,
    grants: GrantStore,
    claims: ClaimStore,
    gate: Gate,
    tokens: TokenService,
    directory: Directory,
    audit_log: AuditLog,
) -> APIRouter:
    def admin(request: Request) -> dict[str, Any]:
        token = tokens.verify(bearer(request))
        if "hub:admin" not in token.get("scopes", []):
            raise HubError(403, "not_permitted", "This needs the hub:admin scope.")
        if request.method != "GET":
            # The token may be ten minutes old. Somebody who lost the role must not use
            # that time to give it back to themselves.
            try:
                still = gate.is_admin(str(token["sub"]))
            except DiscordError:
                raise HubError(502, "upstream_failed", "Discord did not answer the hub.") from None
            if not still:
                raise HubError(403, "not_permitted", "You are no longer an admin.")
        return token

    Admin = Annotated[dict, Depends(admin)]
    router = APIRouter(prefix="/hub/admin", dependencies=[Depends(admin)])

    def valid_id(field: str, value: str) -> str:
        if not DISCORD_ID_RE.fullmatch(value):
            raise HubError(400, "invalid_request", f"Field '{field}' must be a Discord id.")
        return value

    def valid_user(user_id: str) -> str:
        if valid_id("user_id", user_id) in settings.superadmins:
            raise HubError(400, "invalid_request", "A superadmin's tier cannot be changed.")
        return user_id

    def valid_tier(body: TierBody) -> str:
        if body.tier not in TIERS:
            raise HubError(
                400, "invalid_request", f"Field 'tier' must be one of {', '.join(TIERS)}."
            )
        return body.tier

    def audit(actor: dict[str, Any], target: str, old: str | None, new: str | None) -> None:
        if old != new:
            record(actor, target, f"{old or 'unset'} -> {new or 'unset'}")

    def record(actor: dict[str, Any], target: str, detail: str) -> None:
        audit_log.write(
            actor_id=str(actor["sub"]),
            actor_name=str(actor.get("name", "")),
            via="lca",
            claim_id="",
            server=tiers.guild_id,
            channel="",
            action="permissions.change",
            target=target,
            result="ok",
            detail=detail,
        )

    @router.get("/tiers")
    def list_tiers() -> dict[str, Any]:
        listing = tiers.list()
        role_grants, user_grants = grants.list("role"), grants.list("user")
        role_names = directory.role_names() if listing["roles"] or role_grants else {}
        user_ids = [row["id"] for row in listing["users"]] + [key for key, _ in user_grants]
        user_names = directory.user_names(list(dict.fromkeys(user_ids)), tiers.guild_id)
        return {
            "roles": [
                {"id": r["id"], "name": role_names.get(r["id"], ""), "tier": r["tier"]}
                for r in listing["roles"]
            ],
            "users": [
                {"id": u["id"], "name": user_names[u["id"]], "tier": u["tier"]}
                for u in listing["users"]
            ],
            "superadmins": list(settings.superadmins),
            "grants": {
                "roles": [
                    {"id": key, "name": role_names.get(key, ""), "scopes": list(scopes)}
                    for key, scopes in role_grants
                ],
                "users": [
                    {"id": key, "name": user_names[key], "scopes": list(scopes)}
                    for key, scopes in user_grants
                ],
            },
        }

    def set_grant(actor: dict[str, Any], kind: str, key: str, body: GrantBody) -> dict[str, Any]:
        if set(body.scopes) - set(GRANTABLE_SCOPES):
            raise HubError(
                400,
                "invalid_request",
                f"Field 'scopes' may only hold {', '.join(GRANTABLE_SCOPES)}.",
            )
        new = in_order(body.scopes)
        old = grants.set(kind, key, new)
        if old != new:
            record(actor, f"{kind}:{key}", describe(old, new))
        return {"ok": True}

    @router.put("/grants/roles/{role_id}")
    def grant_role(role_id: str, body: GrantBody, actor: Admin) -> dict[str, Any]:
        return set_grant(actor, "role", valid_id("role_id", role_id), body)

    @router.put("/grants/users/{user_id}")
    def grant_user(user_id: str, body: GrantBody, actor: Admin) -> dict[str, Any]:
        return set_grant(actor, "user", valid_id("user_id", user_id), body)

    @router.put("/tiers/roles/{role_id}")
    def put_role(role_id: str, body: TierBody, actor: Admin) -> dict[str, Any]:
        valid_id("role_id", role_id)
        tier = valid_tier(body)
        audit(actor, f"role:{role_id}", tiers.set_role(role_id, tier), tier)
        return {"ok": True}

    @router.delete("/tiers/roles/{role_id}")
    def delete_role(role_id: str, actor: Admin) -> dict[str, Any]:
        valid_id("role_id", role_id)
        audit(actor, f"role:{role_id}", tiers.clear_role(role_id), None)
        return {"ok": True}

    @router.put("/tiers/users/{user_id}")
    def put_user(user_id: str, body: TierBody, actor: Admin) -> dict[str, Any]:
        valid_user(user_id)
        tier = valid_tier(body)
        audit(actor, f"user:{user_id}", tiers.set_user(user_id, tier), tier)
        return {"ok": True}

    @router.delete("/tiers/users/{user_id}")
    def delete_user(user_id: str, actor: Admin) -> dict[str, Any]:
        valid_user(user_id)
        audit(actor, f"user:{user_id}", tiers.clear_user(user_id), None)
        return {"ok": True}

    @router.get("/roles")
    def roles() -> list[dict[str, str]]:
        try:
            return directory.roles()
        except DiscordError as exc:
            log.warning("role lookup failed: %s", exc)
            raise HubError(502, "upstream_failed", "Discord did not answer the hub.") from None

    @router.get("/claims")
    def live_claims(actor: Admin) -> dict[str, Any]:
        superadmin = actor["sub"] in settings.superadmins
        return {
            "claims": [
                {**claim.to_dict(), "via": claim.via}
                for claim in claims.live()
                if superadmin or claims.visible_to_admins(claim)
            ]
        }

    return router
