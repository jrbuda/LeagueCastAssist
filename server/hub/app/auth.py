"""Sign-in and token routes (contract §2.1, §3.4) and ``GET /hub/me``."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

from . import pages
from .audit import AuditLog
from .config import Settings
from .db import Database
from .directory import Directory
from .discord_api import DiscordClient, DiscordError
from .errors import HubError
from .gate import REASONS, Access, Gate, GateRefused
from .ratelimit import RateLimiter, client_ip
from .tokens import RefreshReused, TokenService, bearer, random_token, sha256_hex

log = logging.getLogger("lca.hub")

PENDING_TTL = 10 * 60
CODE_TTL = 60
CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
STATE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")


class TokenRequest(BaseModel):
    grant_type: str
    code: str
    code_verifier: str


class RefreshRequest(BaseModel):
    refresh_token: str
    server: str | None = None  # the default server when missing


class RevokeRequest(BaseModel):
    refresh_token: str


def _challenge_of(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_router(
    *,
    settings: Settings,
    db: Database,
    discord: DiscordClient,
    gate: Gate,
    directory: Directory,
    tokens: TokenService,
    audit_log: AuditLog,
    limiter: RateLimiter,
    clock: Callable[[], float],
) -> APIRouter:
    def rate_limit(request: Request) -> None:
        limiter.hit(client_ip(request))

    auth = APIRouter(prefix="/auth", dependencies=[Depends(rate_limit)])
    router = APIRouter(prefix="/hub")

    def bad(field: str, detail: str | None = None) -> HubError:
        return HubError(400, "invalid_request", detail or f"Field '{field}' is missing or invalid.")

    def audit_auth(
        action: str, user_id: str, name: str, result: str, detail: str = "", server: str = ""
    ) -> None:
        audit_log.write(
            actor_id=user_id,
            actor_name=name,
            via="lca",
            claim_id="",
            server=server,
            channel="",
            action=action,
            target=user_id,
            result=result,
            detail=detail,
        )

    @auth.get("/start", response_model=None)
    def start(
        redirect_port: str = "",
        code_challenge: str = "",
        code_challenge_method: str = "",
        state: str = "",
    ) -> Response:
        port = int(redirect_port) if re.fullmatch(r"[0-9]{4,5}", redirect_port) else 0
        if not 1024 <= port <= 65535:
            raise bad("redirect_port", "Field 'redirect_port' must be a port from 1024 to 65535.")
        if code_challenge_method != "S256":
            raise bad("code_challenge_method", "Field 'code_challenge_method' must be S256.")
        if not CHALLENGE_RE.match(code_challenge):
            raise bad("code_challenge")
        if not STATE_RE.match(state):
            raise bad("state")
        if not settings.discord_configured:
            return pages.not_configured()
        now = int(clock())
        server_state = random_token(32)
        with db.lock:
            db.conn.execute("DELETE FROM auth_pending WHERE expires_at <= ?", (now,))
            db.conn.execute(
                "INSERT INTO auth_pending(state, redirect_port, code_challenge, lca_state, "
                "expires_at) VALUES(?, ?, ?, ?, ?)",
                (server_state, port, code_challenge, state, now + PENDING_TTL),
            )
        return RedirectResponse(discord.authorize_url(server_state), status_code=302)

    @auth.get("/discord/callback", response_model=None)
    def discord_callback(code: str = "", state: str = "", error: str = "") -> Response:
        now = int(clock())
        with db.lock:
            row = db.conn.execute(
                "SELECT redirect_port, code_challenge, lca_state, expires_at "
                "FROM auth_pending WHERE state = ?",
                (state,),
            ).fetchone()
            if row is not None:
                db.conn.execute("DELETE FROM auth_pending WHERE state = ?", (state,))
        if row is None or now >= row["expires_at"]:
            return pages.expired()
        if error or not code:
            log.info("discord sign-in ended with an error: %r", error[:64] or "no code")
            return pages.discord_error()
        try:
            user = discord.user_from_code(code)
            gate.check(user.id)
        except DiscordError as exc:
            log.warning("discord sign-in failed: %s", exc)
            return pages.discord_error()
        except GateRefused as refusal:
            log.info("sign-in refused for %s: %s", user.id, refusal.reason)
            audit_auth("auth.sign_in", user.id, user.name, "gate_refused", refusal.reason)
            return pages.refused(REASONS[refusal.reason])
        auth_code = random_token(32)
        with db.lock:
            db.conn.execute("DELETE FROM auth_codes WHERE expires_at <= ?", (now - CODE_TTL,))
            db.conn.execute(
                "INSERT INTO auth_codes(code_hash, user_id, user_name, code_challenge, "
                "expires_at) VALUES(?, ?, ?, ?, ?)",
                (sha256_hex(auth_code), user.id, user.name, row["code_challenge"], now + CODE_TTL),
            )
        target = (
            f"http://127.0.0.1:{int(row['redirect_port'])}/callback"
            f"?code={auth_code}&state={row['lca_state']}"
        )
        return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store"})

    @auth.post("/token")
    def token(body: TokenRequest) -> JSONResponse:
        if body.grant_type != "authorization_code":
            raise bad("grant_type", "Field 'grant_type' must be authorization_code.")
        if not VERIFIER_RE.match(body.code_verifier):
            raise bad("code_verifier")
        now = int(clock())
        with db.lock:
            row = db.conn.execute(
                "SELECT code_hash, user_id, user_name, code_challenge, expires_at, used_at "
                "FROM auth_codes WHERE code_hash = ?",
                (sha256_hex(body.code),),
            ).fetchone()
            if row is not None and row["used_at"] is None:
                # Single use: the first attempt spends the code, right or wrong.
                db.conn.execute(
                    "UPDATE auth_codes SET used_at = ? WHERE code_hash = ?",
                    (now, row["code_hash"]),
                )
        if row is None or row["used_at"] is not None or now >= row["expires_at"]:
            raise bad("code", "Field 'code' is not a valid, unused sign-in code.")
        if not hmac.compare_digest(_challenge_of(body.code_verifier), row["code_challenge"]):
            raise bad("code_verifier", "Field 'code_verifier' does not match the challenge.")
        user_id, name = row["user_id"], row["user_name"]
        access, servers = _gate_or_raise(user_id, name, "auth.sign_in")
        pair = tokens.pair(
            user_id, name, access.tier, access.scopes, server=access.server, servers=servers
        )
        audit_auth("auth.sign_in", user_id, name, "ok", access.tier, access.server)
        return JSONResponse(pair, headers={"Cache-Control": "no-store"})

    @auth.post("/refresh")
    def refresh(body: RefreshRequest) -> JSONResponse:
        try:
            row = tokens.check_refresh(body.refresh_token)
            # The gate runs before rotation: if it refuses or Discord is down, the
            # client's retry with the same token must not look like reuse.
            access, servers = _gate_or_raise(
                row.user_id, row.user_name, "auth.refresh", body.server, signed_in=True
            )
            pair = tokens.pair(
                row.user_id,
                row.user_name,
                access.tier,
                access.scopes,
                server=access.server,
                servers=servers,
                replaces=body.refresh_token,
            )
        except RefreshReused as reused:
            log.warning("refresh token reuse for %s; family revoked", reused.row.user_id)
            audit_auth(
                "token.reuse_detected",
                reused.row.user_id,
                reused.row.user_name,
                "token_invalid",
                "family revoked",
            )
            raise HubError(401, "token_invalid", "The refresh token is not valid.") from None
        audit_auth("auth.refresh", row.user_id, row.user_name, "ok", access.tier, access.server)
        return JSONResponse(pair, headers={"Cache-Control": "no-store"})

    @auth.post("/revoke")
    def revoke(body: RevokeRequest) -> dict[str, Any]:
        row = tokens.find_refresh(body.refresh_token)
        if row is not None:
            tokens.revoke_family(row.family_id)
            audit_auth("auth.revoke", row.user_id, row.user_name, "ok")
        return {"ok": True}

    def _gate_or_raise(
        user_id: str,
        name: str,
        action: str,
        server: str | None = None,
        *,
        signed_in: bool = False,
    ) -> tuple[Access, list[dict[str, str]]]:
        """Access on ``server`` (or the default one), and every server the user may use."""
        try:
            found = gate.accesses(user_id, signed_in=signed_in)
        except DiscordError as exc:
            log.warning("gate lookup failed: %s", exc)
            raise HubError(502, "upstream_failed", "Discord did not answer the hub.") from None
        except GateRefused as refusal:
            audit_auth(action, user_id, name, "gate_refused", refusal.reason)
            raise HubError(
                403, "gate_refused", f"Access refused: {REASONS[refusal.reason]}."
            ) from None
        access = found.servers[0] if server is None else found.on(server)
        if access is None:
            if server in found.unknown:
                raise HubError(502, "upstream_failed", "Discord did not answer the hub.")
            raise HubError(403, "not_permitted", "You have no access to that Discord server.")
        names = [{"id": a.server, "name": directory.server_name(a.server)} for a in found.servers]
        return access, names

    @router.get("/me")
    def me(request: Request) -> dict[str, Any]:
        claims = tokens.verify(bearer(request))
        return {
            "id": claims["sub"],
            "name": claims.get("name", ""),
            "server": claims["server"],
            "tier": claims.get("tier", "none"),
            "scopes": claims.get("scopes", []),
            "superadmin": claims["sub"] in settings.superadmins,
        }

    router.include_router(auth)
    return router
