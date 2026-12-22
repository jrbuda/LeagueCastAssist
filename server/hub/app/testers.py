"""Testers: who may use a test server (contract §4.4). Only superadmins edit this."""

from __future__ import annotations

from collections.abc import Callable

from .config import Settings
from .db import Database
from .permissions import GRANTABLE_SCOPES, SHARED_SCOPES, TIER_SCOPES


def tester_scopes(shared: bool) -> tuple[str, ...]:
    """Producer scopes, without those for shared resources unless allowed."""
    producer = TIER_SCOPES["producer"]
    if shared:
        return (*producer, *GRANTABLE_SCOPES)
    return tuple(s for s in producer if s not in SHARED_SCOPES)


class TesterStore:
    def __init__(self, db: Database, settings: Settings, clock: Callable[[], float]) -> None:
        self.db = db
        self.settings = settings
        self.clock = clock

    def get(self, server: str, user_id: str) -> bool | None:
        """The tester's ``shared`` flag, or ``None`` if they are not a tester there."""
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT shared FROM testers WHERE guild_id = ? AND user_id = ?",
                (server, user_id),
            ).fetchone()
        return None if row is None else bool(row["shared"])

    def set(self, server: str, user_id: str, shared: bool) -> bool | None:
        """Returns the previous flag, or ``None`` when they were not a tester."""
        with self.db.lock:
            old = self.get(server, user_id)
            self.db.conn.execute(
                "INSERT INTO testers(guild_id, user_id, shared, updated_at) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(guild_id, user_id) DO UPDATE SET shared = excluded.shared, "
                "updated_at = excluded.updated_at",
                (server, user_id, int(shared), int(self.clock())),
            )
        return old

    def remove(self, server: str, user_id: str) -> bool | None:
        with self.db.lock:
            old = self.get(server, user_id)
            self.db.conn.execute(
                "DELETE FROM testers WHERE guild_id = ? AND user_id = ?", (server, user_id)
            )
        return old

    def list(self, server: str) -> list[tuple[str, bool]]:
        with self.db.lock:
            rows = self.db.conn.execute(
                "SELECT user_id, shared FROM testers WHERE guild_id = ? ORDER BY user_id",
                (server,),
            ).fetchall()
        return [(str(r["user_id"]), bool(r["shared"])) for r in rows]

    def current_scopes(self, server: str, user_id: str, scopes: tuple[str, ...]) -> tuple[str, ...]:
        """``scopes`` from an access token, cut to what the user has on a test server *now*.

        An access token lives 10 minutes; this is what makes removing a tester count at
        their next claim call instead.
        """
        if server == self.settings.discord_guild_id:
            return scopes
        if server not in self.settings.test_servers:
            return ()
        if user_id in self.settings.superadmins:
            return scopes
        shared = self.get(server, user_id)
        if shared is None:
            return ()
        allowed = tester_scopes(shared)
        return tuple(s for s in scopes if s in allowed)
