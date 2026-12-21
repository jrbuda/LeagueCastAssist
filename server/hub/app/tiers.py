"""Tier mapping storage and resolution (contract §4.3)."""

from __future__ import annotations

from collections.abc import Callable

from .config import Settings
from .db import Database
from .permissions import TIERS, highest


class TierStore:
    """The tiers of one guild: the one the hub governs, unless ``guild_id`` names another.

    Every query is limited to that guild, so a tier given in one Discord server never
    applies in another, even to someone who is in both.
    """

    def __init__(
        self,
        db: Database,
        settings: Settings,
        clock: Callable[[], float],
        guild_id: str | None = None,
    ) -> None:
        self.guild_id = settings.discord_guild_id if guild_id is None else guild_id
        self.db = db
        self.settings = settings
        self.clock = clock

    def resolve(self, user_id: str, role_ids: list[str]) -> str:
        """Superadmin, else the user's row, else the highest role tier, else ``none``."""
        if user_id in self.settings.superadmins:
            return "admin"
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT tier FROM user_tiers WHERE guild_id = ? AND user_id = ?",
                (self.guild_id, user_id),
            ).fetchone()
            if row is not None:
                return str(row["tier"])
            if not role_ids:
                return "none"
            marks = ",".join("?" for _ in role_ids)
            rows = self.db.conn.execute(
                f"SELECT tier FROM role_tiers WHERE guild_id = ? AND role_id IN ({marks})",
                (self.guild_id, *role_ids),
            ).fetchall()
        return highest([str(r["tier"]) for r in rows])

    def set_role(self, role_id: str, tier: str) -> str | None:
        return self._set("role_tiers", "role_id", role_id, tier)

    def set_user(self, user_id: str, tier: str) -> str | None:
        return self._set("user_tiers", "user_id", user_id, tier)

    def clear_role(self, role_id: str) -> str | None:
        return self._clear("role_tiers", "role_id", role_id)

    def clear_user(self, user_id: str) -> str | None:
        return self._clear("user_tiers", "user_id", user_id)

    def list(self) -> dict[str, list[dict[str, str]]]:
        with self.db.lock:
            roles = self.db.conn.execute(
                "SELECT role_id, tier FROM role_tiers WHERE guild_id = ? ORDER BY role_id",
                (self.guild_id,),
            ).fetchall()
            users = self.db.conn.execute(
                "SELECT user_id, tier FROM user_tiers WHERE guild_id = ? ORDER BY user_id",
                (self.guild_id,),
            ).fetchall()
        return {
            "roles": [{"id": r["role_id"], "tier": r["tier"]} for r in roles],
            "users": [{"id": u["user_id"], "tier": u["tier"]} for u in users],
        }

    # Returns the previous tier, or None when there was none.
    def _set(self, table: str, column: str, key: str, tier: str) -> str | None:
        if tier not in TIERS:
            raise ValueError(f"unknown tier {tier!r}; use one of {', '.join(TIERS)}")
        with self.db.lock:
            old = self.db.conn.execute(
                f"SELECT tier FROM {table} WHERE guild_id = ? AND {column} = ?",
                (self.guild_id, key),
            ).fetchone()
            self.db.conn.execute(
                f"INSERT INTO {table}(guild_id, {column}, tier, updated_at) VALUES(?, ?, ?, ?) "
                f"ON CONFLICT(guild_id, {column}) DO UPDATE SET tier = excluded.tier, "
                "updated_at = excluded.updated_at",
                (self.guild_id, key, tier, int(self.clock())),
            )
        return None if old is None else str(old["tier"])

    def _clear(self, table: str, column: str, key: str) -> str | None:
        with self.db.lock:
            old = self.db.conn.execute(
                f"SELECT tier FROM {table} WHERE guild_id = ? AND {column} = ?",
                (self.guild_id, key),
            ).fetchone()
            self.db.conn.execute(
                f"DELETE FROM {table} WHERE guild_id = ? AND {column} = ?", (self.guild_id, key)
            )
        return None if old is None else str(old["tier"])
