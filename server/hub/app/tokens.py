"""Access tokens, refresh tokens and verification (contract §3).

Refresh tokens are opaque and stored as SHA-256 only. Every use rotates them;
presenting a rotated one revokes the whole family (reuse detection), except right
after the rotation: then the answer was most likely lost on the way.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import jwt
from fastapi import Request

from .config import Settings
from .db import Database
from .errors import HubError
from .keys import KeyStore

ACCESS_TTL = 10 * 60
CLAIM_TOKEN_TTL = 60
REFRESH_TTL = 14 * 24 * 60 * 60
# This long after its rotation a token works again, if nobody has used the new one.
REFRESH_GRACE = 60
SKEW = 30
# "Rotated" at this time: replaced before anybody used it. Using it now is reuse.
SUPERSEDED = 0
AUDIENCES = ["hub", "voicebots", "overlay", "leaguestream", "media"]
REFRESH_PREFIX = "rt_"

# Resource kind -> the service that owns it (contract §5.2).
RESOURCE_SERVICE = {
    "voicebots": "voicebots",
    "overlay": "overlay",
    "autostream": "leaguestream",
    "threeview": "leaguestream",
    "pov-node": "leaguestream",
}


def service_of(resource: str) -> str:
    return RESOURCE_SERVICE[resource.split(":", 1)[0]]


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def random_token(nbytes: int) -> str:
    """``nbytes`` random bytes, base64url without padding."""
    return secrets.token_urlsafe(nbytes)


@dataclass(frozen=True)
class RefreshRow:
    token_hash: str
    family_id: str
    user_id: str
    user_name: str
    expires_at: int
    rotated_at: int | None
    revoked_at: int | None


class RefreshReused(Exception):
    def __init__(self, row: RefreshRow) -> None:
        super().__init__("refresh token reused")
        self.row = row


class TokenService:
    def __init__(
        self, keys: KeyStore, db: Database, settings: Settings, clock: Callable[[], float]
    ) -> None:
        self.keys = keys
        self.db = db
        self.settings = settings
        self.clock = clock

    # -- issuing -------------------------------------------------------------

    def access_token(
        self,
        user_id: str,
        name: str,
        tier: str,
        scopes: tuple[str, ...],
        server: str | None = None,
    ):
        """A token that acts on ``server`` only; The Archives when none is given."""
        now = int(self.clock())
        exp = now + ACCESS_TTL
        claims = {
            "iss": self.settings.issuer,
            "sub": user_id,
            "name": name,
            "aud": list(AUDIENCES),
            "server": self.settings.discord_guild_id if server is None else server,
            "tier": tier,
            "scopes": list(scopes),
            "iat": now,
            "nbf": now,
            "exp": exp,
            "jti": random_token(16),
            "typ": "access",
        }
        return self.keys.sign(claims), exp

    def refresh_token(self, user_id: str, name: str, family_id: str | None = None):
        """Make and store a refresh token."""
        now = int(self.clock())
        token = REFRESH_PREFIX + random_token(32)
        exp = now + REFRESH_TTL
        with self.db.lock:
            self.db.conn.execute(
                "INSERT INTO refresh_tokens(token_hash, family_id, user_id, user_name, "
                "issued_at, expires_at) VALUES(?, ?, ?, ?, ?, ?)",
                (sha256_hex(token), family_id or random_token(16), user_id, name, now, exp),
            )
        return token, exp

    def pair(
        self,
        user_id: str,
        name: str,
        tier: str,
        scopes: tuple[str, ...],
        family_id: str | None = None,
        *,
        server: str | None = None,
        servers: list[dict[str, str]] | None = None,
        replaces: str | None = None,
    ) -> dict[str, Any]:
        """A new token pair. ``replaces`` is the refresh token that it was asked with."""
        server = self.settings.discord_guild_id if server is None else server
        # Signed first: if that fails, the client still has a usable refresh token.
        access, access_exp = self.access_token(user_id, name, tier, scopes, server)
        if replaces is None:
            refresh, refresh_exp = self.refresh_token(user_id, name, family_id)
        else:
            refresh, refresh_exp = self._rotate(replaces)
        return {
            "access_token": access,
            "access_expires_at": access_exp,
            "refresh_token": refresh,
            "refresh_expires_at": refresh_exp,
            "user": {
                "id": user_id,
                "name": name,
                "server": server,
                "tier": tier,
                "scopes": list(scopes),
                "servers": servers or [],
                "superadmin": user_id in self.settings.superadmins,
            },
        }

    def claim_tokens(
        self, claim: dict[str, Any], scopes: list[str] | tuple[str, ...]
    ) -> dict[str, str]:
        """One claim token per service the claim touches (contract §3.3)."""
        by_service: dict[str, list[str]] = {}
        for resource in claim["resources"]:
            by_service.setdefault(service_of(resource), []).append(resource)
        now = int(self.clock())
        out: dict[str, str] = {}
        for service, resources in by_service.items():
            claims = {
                "iss": self.settings.issuer,
                "sub": claim["user_id"],
                "name": claim["name"],
                "aud": service,
                "claim_id": claim["id"],
                "server": claim["server"],
                "channel": claim["channel"],
                "resources": resources,
                "scopes": [s for s in scopes if s.split(":", 1)[0] == service],
                "iat": now,
                "nbf": now,
                "exp": now + CLAIM_TOKEN_TTL,
                "jti": random_token(16),
                "typ": "claim",
            }
            out[service] = self.keys.sign(claims)
        return out

    # -- refresh tokens -------------------------------------------------------

    def find_refresh(self, token: str) -> RefreshRow | None:
        if not token.startswith(REFRESH_PREFIX):
            return None
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT token_hash, family_id, user_id, user_name, expires_at, rotated_at, "
                "revoked_at FROM refresh_tokens WHERE token_hash = ?",
                (sha256_hex(token),),
            ).fetchone()
        return None if row is None else RefreshRow(**dict(row))

    def check_refresh(self, token: str) -> RefreshRow:
        """Return the row of a usable refresh token, without rotating it (contract §3.4).

        Raises ``RefreshReused`` (family already revoked) for a rotated token and
        ``HubError 401 token_invalid`` for an unknown, revoked or expired one.
        """
        now = int(self.clock())
        with self.db.lock:
            row = self.find_refresh(token)
            if row is None or row.revoked_at is not None:
                raise HubError(401, "token_invalid", "The refresh token is not valid.")
            if row.rotated_at is not None and not self._answer_was_lost(row, now):
                self.revoke_family(row.family_id)
                raise RefreshReused(row)
            if now >= row.expires_at:
                raise HubError(401, "token_invalid", "The refresh token has expired.")
        return row

    _LATER = "family_id = ? AND rowid > (SELECT rowid FROM refresh_tokens WHERE token_hash = ?)"

    def _answer_was_lost(self, row: RefreshRow, now: int) -> bool:
        """Whether a rotated token may be used again: just now, and its successor unused."""
        if row.rotated_at == SUPERSEDED or now - row.rotated_at > REFRESH_GRACE:
            return False
        used = self.db.conn.execute(
            f"SELECT 1 FROM refresh_tokens WHERE {self._LATER} AND rotated_at > ? LIMIT 1",
            (row.family_id, row.token_hash, SUPERSEDED),
        ).fetchone()
        return used is None

    def _rotate(self, token: str) -> tuple[str, int]:
        """Put a new refresh token in the place of ``token``.

        Checked again here, under the lock: a sign-out may have come in between. Call
        only after every other check passed, so a refusal (gate, Discord down) leaves
        the token usable for the client's retry.
        """
        with self.db.lock:
            row = self.check_refresh(token)
            conn = self.db.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE refresh_tokens SET rotated_at = COALESCE(rotated_at, ?) "
                    "WHERE token_hash = ?",
                    (int(self.clock()), row.token_hash),
                )
                conn.execute(
                    f"UPDATE refresh_tokens SET rotated_at = ? WHERE {self._LATER} "
                    "AND rotated_at IS NULL",
                    (SUPERSEDED, row.family_id, row.token_hash),
                )
                new = self.refresh_token(row.user_id, row.user_name, row.family_id)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return new

    def revoke_family(self, family_id: str) -> None:
        with self.db.lock:
            self.db.conn.execute(
                "UPDATE refresh_tokens SET revoked_at = ? "
                "WHERE family_id = ? AND revoked_at IS NULL",
                (int(self.clock()), family_id),
            )

    # -- verification (contract §3.5) ----------------------------------------

    def verify(self, token: str, *, audience: str = "hub", typ: str = "access") -> dict:
        invalid = HubError(401, "token_invalid", "The token is not valid.")
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError:
            raise invalid from None
        jwk = next((k for k in self.keys.jwks()["keys"] if k["kid"] == kid), None)
        if jwk is None:
            raise invalid
        try:
            claims = jwt.decode(
                token,
                jwt.PyJWK(jwk).key,
                algorithms=["EdDSA"],
                issuer=self.settings.issuer,
                # Time is checked below against the hub clock, with the contract's skew.
                options={
                    "verify_exp": False,
                    "verify_nbf": False,
                    "verify_iat": False,
                    "verify_aud": False,
                    "require": ["iss", "sub", "aud", "iat", "nbf", "exp", "typ", "server"],
                },
            )
        except jwt.PyJWTError:
            raise invalid from None
        now = self.clock()
        if now > claims["exp"] + SKEW or now < claims["nbf"] - SKEW:
            raise invalid
        aud = claims["aud"]
        if typ == "access" and not (isinstance(aud, list) and audience in aud):
            raise invalid
        if typ == "claim" and aud != audience:
            raise invalid
        if claims["typ"] != typ:
            raise invalid
        return claims


def bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise HubError(401, "token_missing", "No bearer token.")
    return value.strip()
