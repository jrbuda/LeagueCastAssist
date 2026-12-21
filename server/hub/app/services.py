"""Service credentials for the web panels (contract §8). Only SHA-256 is stored."""

from __future__ import annotations

import hmac
from collections.abc import Callable

from .db import Database
from .tokens import random_token, sha256_hex

SERVICE_IDS = ("svc_voicebots", "svc_leaguestream")


class ServiceError(Exception):
    """A credential operation was refused; the message says why."""


class ServiceStore:
    def __init__(self, db: Database, clock: Callable[[], float]) -> None:
        self.db = db
        self.clock = clock

    def create(self, service_id: str) -> str:
        """Create the credential, or replace a disabled one. Returns the secret once."""
        if service_id not in SERVICE_IDS:
            raise ServiceError(f"unknown service {service_id}")
        secret = random_token(32)
        with self.db.lock:
            # One statement, so an active credential is never replaced by accident.
            cur = self.db.conn.execute(
                "INSERT INTO services(id, secret_sha256, created_at) VALUES(?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET secret_sha256 = excluded.secret_sha256, "
                "created_at = excluded.created_at, disabled_at = NULL "
                "WHERE services.disabled_at IS NOT NULL",
                (service_id, sha256_hex(secret), int(self.clock())),
            )
            if cur.rowcount != 1:
                raise ServiceError(f"{service_id} already has a credential; disable it first")
        return secret

    def disable(self, service_id: str) -> None:
        with self.db.lock:
            cur = self.db.conn.execute(
                "UPDATE services SET disabled_at = ? WHERE id = ? AND disabled_at IS NULL",
                (int(self.clock()), service_id),
            )
        if cur.rowcount != 1:
            raise ServiceError(f"{service_id} has no active credential")

    def verify(self, service_id: str, secret: str) -> bool:
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT secret_sha256 FROM services WHERE id = ? AND disabled_at IS NULL",
                (service_id,),
            ).fetchone()
        expected = "0" * 64 if row is None else str(row["secret_sha256"])
        return hmac.compare_digest(sha256_hex(secret), expected) and row is not None
