"""Grants: single scopes on top of the producer tier (contract §4.3).

Like tiers, every row names the guild it was given in and counts only there.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from .config import Settings
from .db import Database
from .permissions import GRANTABLE_SCOPES

KINDS = ("role", "user")


def in_order(scopes: Iterable[str]) -> tuple[str, ...]:
    given = set(scopes)
    return tuple(s for s in GRANTABLE_SCOPES if s in given)


class GrantStore:
    def __init__(self, db: Database, settings: Settings, clock: Callable[[], float]) -> None:
        self.guild_id = settings.discord_guild_id
        self.db = db
        self.clock = clock

    def resolve(self, user_id: str, role_ids: list[str]) -> tuple[str, ...]:
        """Everything granted to the user or to one of their roles, whatever their tier."""
        marks = ",".join("?" for _ in role_ids)
        with self.db.lock:
            rows = self.db.conn.execute(
                "SELECT scope FROM grants WHERE guild_id = ? AND ((kind = 'user' AND "
                f"target_id = ?) OR (kind = 'role' AND target_id IN ({marks})))",
                (self.guild_id, user_id, *role_ids),
            ).fetchall()
        return in_order(r["scope"] for r in rows)

    def set(self, kind: str, target_id: str, scopes: Iterable[str]) -> tuple[str, ...]:
        """Replace the whole list; an empty one removes the grant. Returns the old list."""
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        scopes = list(scopes)
        refused = sorted(set(scopes) - set(GRANTABLE_SCOPES))
        if refused:
            raise ValueError(f"cannot be granted: {', '.join(refused)}")
        now = int(self.clock())
        with self.db.lock:
            conn = self.db.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                where = "guild_id = ? AND kind = ? AND target_id = ?"
                key = (self.guild_id, kind, target_id)
                old = in_order(
                    r["scope"] for r in conn.execute(f"SELECT scope FROM grants WHERE {where}", key)
                )
                conn.execute(f"DELETE FROM grants WHERE {where}", key)
                conn.executemany(
                    "INSERT INTO grants(guild_id, kind, target_id, scope, updated_at) "
                    "VALUES(?, ?, ?, ?, ?)",
                    [(*key, scope, now) for scope in in_order(scopes)],
                )
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        return old

    def list(self, kind: str) -> list[tuple[str, tuple[str, ...]]]:
        with self.db.lock:
            rows = self.db.conn.execute(
                "SELECT target_id, scope FROM grants WHERE guild_id = ? AND kind = ? "
                "ORDER BY target_id",
                (self.guild_id, kind),
            ).fetchall()
        found: dict[str, list[str]] = {}
        for row in rows:
            found.setdefault(row["target_id"], []).append(row["scope"])
        return [(target, in_order(scopes)) for target, scopes in found.items()]


def describe(old: tuple[str, ...], new: tuple[str, ...]) -> str:
    """The audit detail of a change."""
    return f"grants: {','.join(old) or 'none'} -> {','.join(new) or 'none'}"
