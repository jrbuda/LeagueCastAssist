"""Claim storage and rules (contract §5.2, §6).

A claim is live while ``ended_at IS NULL`` and ``now < renewed_at + 90``. There is
no timer: every read and write first ends the claims that are past due, so a hub
restart can neither keep a claim alive nor end one early. Writes run in one
``BEGIN IMMEDIATE`` transaction so racing claims get exactly one winner.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from .audit import AuditLog
from .config import Settings
from .db import Database
from .errors import HubError
from .permissions import SHARED_SCOPES
from .tokens import RESOURCE_SERVICE, random_token

CLAIM_TTL = 90
RENEW_EVERY = 30

# Scope needed to claim each kind of resource (contract §6.1).
RESOURCE_SCOPE = {
    "voicebots": "voicebots:start",
    "overlay": "overlay:publish",
    "autostream": "leaguestream:solo",
    "threeview": "leaguestream:pov",
    "pov-node": "leaguestream:pov",
}
CHANNEL_KINDS = ("overlay", "autostream")
PLAIN_KINDS = ("voicebots", "threeview")  # the kind is the whole id
# While one of these kinds is held, the other cannot be (contract §5.2).
MODE_KINDS = ("autostream", "threeview")


def kind_of(resource: str) -> str:
    return resource.split(":", 1)[0]


def needs_machines(resource: str) -> bool:
    """Whether a claim on it switches LeagueStream's machines on (contract §11.6)."""
    return RESOURCE_SERVICE[kind_of(resource)] == "leaguestream"


def kept_of(claim: Claim, gone: list[str]) -> list[str]:
    return [r for r in claim.resources if r not in gone]


def modes_in(resources: list[str]) -> set[str]:
    return {kind for r in resources if (kind := kind_of(r)) in MODE_KINDS}


@dataclass
class Claim:
    id: str
    user_id: str
    name: str
    server: str
    channel: str
    via: str
    created_at: int
    renewed_at: int
    renew_count: int
    ended_at: int | None
    end_reason: str | None
    resources: list[str] = field(default_factory=list)
    answer_by: int | None = None  # the holder is asked whether the nodes are still needed

    @property
    def expires_at(self) -> int:
        return self.renewed_at + CLAIM_TTL

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "server": self.server,
            "channel": self.channel,
            "user_id": self.user_id,
            "name": self.name,
            "resources": list(self.resources),
            "created_at": self.created_at,
            "renewed_at": self.renewed_at,
            "expires_at": self.expires_at,
            "answer_by": self.answer_by,
        }


@dataclass(frozen=True)
class Actor:
    user_id: str
    name: str
    scopes: tuple[str, ...]
    server: str
    via: str = "lca"


class ClaimStore:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        audit_log: AuditLog,
        clock: Callable[[], float],
        on_change: Callable[[], None] = lambda: None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.audit_log = audit_log
        self.clock = clock
        self.on_change = on_change
        # Set by the power manager. In memory: after a restart the hour starts again.
        self.answer_by: dict[str, int] = {}
        self.still_here: dict[str, float] = {}
        self.power_doc: Callable[[], dict[str, Any]] = lambda: {"machines": [], "held_until": None}

    # -- plumbing ------------------------------------------------------------

    @contextmanager
    def _txn(self) -> Iterator[tuple[sqlite3.Connection, list[dict[str, Any]]]]:
        """One immediate transaction. Audit records are written after commit."""
        records: list[dict[str, Any]] = []
        with self.db.lock:
            conn = self.db.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn, records
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        for record in records:
            self.audit_log.write(**record)
        if records:
            self.on_change()

    @staticmethod
    def _record(
        claim: Claim, action: str, actor: Actor | None = None, detail: str = ""
    ) -> dict[str, Any]:
        return {
            "actor_id": actor.user_id if actor else claim.user_id,
            "actor_name": actor.name if actor else claim.name,
            "via": actor.via if actor else claim.via,
            "claim_id": claim.id,
            "server": claim.server,
            "channel": claim.channel,
            "action": action,
            "target": ",".join(claim.resources),
            "result": "ok",
            "detail": detail,
        }

    def _load(self, conn: sqlite3.Connection, where: str, args: tuple = ()) -> list[Claim]:
        rows = conn.execute(
            "SELECT id, user_id, name, server, channel, via, created_at, renewed_at, renew_count, "
            f"ended_at, end_reason FROM claims WHERE {where} ORDER BY created_at, id",
            args,
        ).fetchall()
        claims = [Claim(**dict(r)) for r in rows]
        for claim in claims:
            claim.answer_by = self.answer_by.get(claim.id)
            claim.resources = [
                r["resource"]
                for r in conn.execute(
                    "SELECT resource FROM claim_resources WHERE claim_id = ? ORDER BY rowid",
                    (claim.id,),
                )
            ]
        return claims

    def _expire_due(self, conn: sqlite3.Connection, records: list[dict[str, Any]]) -> None:
        now = int(self.clock())
        for claim in self._load(conn, "ended_at IS NULL AND renewed_at + ? <= ?", (CLAIM_TTL, now)):
            conn.execute(
                "UPDATE claims SET ended_at = ?, end_reason = 'expired' WHERE id = ?",
                (claim.expires_at, claim.id),
            )
            records.append(self._record(claim, "claim.expire"))

    def _live(self, conn: sqlite3.Connection) -> list[Claim]:
        return self._load(conn, "ended_at IS NULL")

    def _offered_nodes(self, conn: sqlite3.Connection) -> set[str]:
        return {r["name"] for r in conn.execute("SELECT name FROM nodes WHERE available = 1")}

    # -- validation ------------------------------------------------------------

    def _check_resources(
        self, conn: sqlite3.Connection, channel: str, resources: list[str], actor: Actor
    ) -> None:
        offered_nodes = self._offered_nodes(conn)
        for resource in resources:
            kind, _, rest = resource.partition(":")
            if kind not in RESOURCE_SERVICE or (kind in PLAIN_KINDS) != (resource == kind):
                raise HubError(404, "not_found", f"Unknown resource '{resource}'.")
            if kind in CHANNEL_KINDS:
                if rest not in self.settings.channels:
                    raise HubError(404, "not_found", f"Unknown resource '{resource}'.")
                if rest != channel:
                    raise HubError(
                        400,
                        "invalid_request",
                        f"Field 'resources': '{resource}' does not belong to channel {channel}.",
                    )
            if kind == "pov-node" and rest not in offered_nodes:
                raise HubError(404, "not_found", f"Node '{rest}' is not offered.")
        missing = sorted({RESOURCE_SCOPE[kind_of(r)] for r in resources} - set(actor.scopes))
        if missing:
            raise HubError(
                403, "not_permitted", f"Claiming these resources needs {', '.join(missing)}."
            )

    @staticmethod
    def _check_one_mode(resources: list[str]) -> None:
        if len(modes_in(resources)) > 1:
            raise HubError(
                400,
                "invalid_request",
                "Field 'resources': autostream and the three-lane view cannot run together.",
            )

    def _conflicts(
        self, conn: sqlite3.Connection, server: str, resources: list[str], exclude: str | None
    ) -> list[dict[str, str]]:
        """Each server has its own ``voicebots``; everything else exists once.

        A held three-lane view also blocks every autostream, and the other way round.
        """
        conflicts = []
        modes = modes_in(resources)
        blocked_by = {kind for kind in MODE_KINDS if modes - {kind}}
        for claim in self._live(conn):
            if claim.id == exclude:
                continue
            for resource in claim.resources:
                if resource == "voicebots" and claim.server != server:
                    continue
                if resource in resources or kind_of(resource) in blocked_by:
                    conflicts.append(
                        {"resource": resource, "name": claim.name, "channel": claim.channel}
                    )
        return conflicts

    @staticmethod
    def _conflict_error(conflicts: list[dict[str, str]]) -> HubError:
        detail = "; ".join(
            f"{c['resource']} is held by {c['name']} on {c['channel']}" for c in conflicts
        )
        return HubError(409, "claimed_by_other", detail, conflicts=conflicts)

    def _held_by(self, conn: sqlite3.Connection, claim_id: str, actor: Actor) -> Claim:
        found = self._load(conn, "id = ?", (claim_id,))
        if not found:
            raise HubError(404, "not_found", "No such claim.")
        claim = found[0]
        if claim.user_id != actor.user_id:
            raise HubError(403, "not_permitted", "Only the holder may do this.")
        if claim.ended_at is not None:
            raise HubError(410, "claim_ended", f"The claim has ended ({claim.end_reason}).")
        return claim

    @staticmethod
    def _same_server(claim: Claim, actor: Actor) -> None:
        """The scopes in hand are for one server; they say nothing about another's claim."""
        if claim.server != actor.server:
            raise HubError(403, "not_permitted", "The claim is on another Discord server.")

    @staticmethod
    def _clean(resources: list[str]) -> list[str]:
        return list(dict.fromkeys(r.strip() for r in resources if r.strip()))

    # -- operations ------------------------------------------------------------

    def create(self, actor: Actor, channel: str, resources: list[str]) -> Claim:
        if channel not in self.settings.channels:
            raise HubError(404, "not_found", f"Unknown channel '{channel}'.")
        wanted = self._clean(resources)
        if not wanted:
            raise HubError(400, "invalid_request", "Field 'resources' must name at least one.")
        with self._txn() as (conn, records):
            self._expire_due(conn, records)
            self._check_resources(conn, channel, wanted, actor)
            self._check_one_mode(wanted)
            mine = [
                c
                for c in self._live(conn)
                if (c.user_id, c.server, c.channel) == (actor.user_id, actor.server, channel)
            ]
            if mine:
                raise HubError(
                    409,
                    "already_claimed_by_you",
                    f"You already hold a claim on {channel}.",
                    claim=mine[0].to_dict(),
                )
            conflicts = self._conflicts(conn, actor.server, wanted, exclude=None)
            if conflicts:
                raise self._conflict_error(conflicts)
            now = int(self.clock())
            claim = Claim(
                id="clm_" + random_token(16),
                user_id=actor.user_id,
                name=actor.name,
                server=actor.server,
                channel=channel,
                via=actor.via,
                created_at=now,
                renewed_at=now,
                renew_count=0,
                ended_at=None,
                end_reason=None,
                resources=wanted,
            )
            conn.execute(
                "INSERT INTO claims(id, user_id, name, server, channel, via, created_at, "
                "renewed_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (claim.id, claim.user_id, claim.name, claim.server, channel, claim.via, now, now),
            )
            conn.executemany(
                "INSERT INTO claim_resources(claim_id, resource) VALUES(?, ?)",
                [(claim.id, r) for r in wanted],
            )
            records.append(self._record(claim, "claim.create", actor))
        return claim

    def renew(self, actor: Actor, claim_id: str) -> Claim:
        with self._txn() as (conn, records):
            self._expire_due(conn, records)
            claim = self._held_by(conn, claim_id, actor)
            self._same_server(claim, actor)
            lost = self._lost(claim, actor.scopes)
            if lost and (
                claim.server != self.settings.discord_guild_id or not kept_of(claim, lost)
            ):
                self._end(conn, records, claim, actor)
            else:
                if lost:
                    # Else it would block a resource that its holder may not even use.
                    self._drop(conn, claim, lost)
                    records.append(
                        self._record(
                            claim, "claim.change", actor, f"access removed: {','.join(lost)}"
                        )
                    )
                claim.renewed_at = int(self.clock())
                claim.renew_count += 1
                conn.execute(
                    "UPDATE claims SET renewed_at = ?, renew_count = ? WHERE id = ?",
                    (claim.renewed_at, claim.renew_count, claim.id),
                )
                if claim.renew_count == 1 or claim.renew_count % 10 == 0:
                    records.append(
                        self._record(claim, "claim.renew", actor, f"renew {claim.renew_count}")
                    )
        # Raised out here, because an error inside would roll the ending back.
        if claim.ended_at is not None:
            raise HubError(410, "claim_ended", f"The claim has ended ({claim.end_reason}).")
        return claim

    def answer(self, actor: Actor, claim_id: str) -> Claim:
        """The holder still needs the nodes. Counts as a renew."""
        claim = self.renew(actor, claim_id)
        self.still_here[claim.id] = self.clock()
        self.answer_by.pop(claim.id, None)
        claim.answer_by = None
        return claim

    def release_idle(self, claim_id: str) -> None:
        """Nobody answered: take the LeagueStream resources out of the claim."""
        with self._txn() as (conn, records):
            self._expire_due(conn, records)
            for claim in self._load(conn, "id = ? AND ended_at IS NULL", (claim_id,)):
                gone = [r for r in claim.resources if needs_machines(r)]
                self._drop(conn, claim, gone)
                if not claim.resources:
                    conn.execute(
                        "UPDATE claims SET ended_at = ?, end_reason = 'idle' WHERE id = ?",
                        (int(self.clock()), claim.id),
                    )
                records.append(self._record(claim, "claim.idle_release", detail=",".join(gone)))

    @staticmethod
    def _drop(conn: sqlite3.Connection, claim: Claim, gone: list[str]) -> None:
        conn.executemany(
            "DELETE FROM claim_resources WHERE claim_id = ? AND resource = ?",
            [(claim.id, r) for r in gone],
        )
        claim.resources = kept_of(claim, gone)

    @staticmethod
    def _lost(claim: Claim, scopes: tuple[str, ...]) -> list[str]:
        """What the claim holds without the scope for it."""
        return [r for r in claim.resources if RESOURCE_SCOPE[kind_of(r)] not in scopes]

    def _end(
        self,
        conn: sqlite3.Connection,
        records: list[dict[str, Any]],
        claim: Claim,
        actor: Actor,
    ) -> None:
        home = claim.server == self.settings.discord_guild_id
        claim.ended_at = int(self.clock())
        claim.end_reason = "access removed" if home else "tester access removed"
        conn.execute(
            "UPDATE claims SET ended_at = ?, end_reason = ? WHERE id = ?",
            (claim.ended_at, claim.end_reason, claim.id),
        )
        records.append(self._record(claim, "claim.force_release", actor, claim.end_reason))

    def end_without_access(
        self, actor: Actor, server: str, user_id: str, scopes: tuple[str, ...]
    ) -> None:
        """End the user's claims on a test server that need more than ``scopes``."""
        with self._txn() as (conn, records):
            self._expire_due(conn, records)
            for claim in self._live(conn):
                theirs = (claim.server, claim.user_id) == (server, user_id)
                if theirs and self._lost(claim, scopes):
                    self._end(conn, records, claim, actor)

    def server_of(self, claim_id: str) -> str:
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT server FROM claims WHERE id = ?", (claim_id,)
            ).fetchone()
        if row is None:
            raise HubError(404, "not_found", "No such claim.")
        return str(row["server"])

    def visible_to_admins(self, claim: Claim) -> bool:
        """The Archives' claims, and a tester's that holds something The Archives shares."""
        return claim.server == self.settings.discord_guild_id or any(
            RESOURCE_SCOPE[kind_of(r)] in SHARED_SCOPES for r in claim.resources
        )

    def change(self, actor: Actor, claim_id: str, add: list[str], remove: list[str]) -> Claim:
        add, remove = self._clean(add), self._clean(remove)
        with self._txn() as (conn, records):
            self._expire_due(conn, records)
            claim = self._held_by(conn, claim_id, actor)
            self._same_server(claim, actor)
            new_add = [r for r in add if r not in claim.resources]
            kept = [r for r in [*claim.resources, *new_add] if r not in remove]
            if new_add:
                self._check_resources(conn, claim.channel, new_add, actor)
                self._check_one_mode(kept)
                conflicts = self._conflicts(conn, claim.server, new_add, exclude=claim.id)
                if conflicts:
                    raise self._conflict_error(conflicts)
            conn.execute("DELETE FROM claim_resources WHERE claim_id = ?", (claim.id,))
            conn.executemany(
                "INSERT INTO claim_resources(claim_id, resource) VALUES(?, ?)",
                [(claim.id, r) for r in kept],
            )
            before = ",".join(claim.resources)
            claim.resources = kept
            if not kept:
                claim.ended_at = int(self.clock())
                claim.end_reason = "released"
                conn.execute(
                    "UPDATE claims SET ended_at = ?, end_reason = 'released' WHERE id = ?",
                    (claim.ended_at, claim.id),
                )
                records.append(
                    self._record(claim, "claim.release", actor, "every resource removed")
                )
            else:
                records.append(self._record(claim, "claim.change", actor, f"was {before}"))
        return claim

    def release(self, actor: Actor, claim_id: str) -> None:
        with self._txn() as (conn, records):
            self._expire_due(conn, records)
            claim = self._held_by(conn, claim_id, actor)
            conn.execute(
                "UPDATE claims SET ended_at = ?, end_reason = 'released' WHERE id = ?",
                (int(self.clock()), claim.id),
            )
            records.append(self._record(claim, "claim.release", actor))

    def force_release(self, actor: Actor, claim_id: str, reason: str) -> None:
        with self._txn() as (conn, records):
            self._expire_due(conn, records)
            found = self._load(conn, "id = ?", (claim_id,))
            if not found:
                raise HubError(404, "not_found", "No such claim.")
            claim = found[0]
            superadmin = actor.user_id in self.settings.superadmins
            if not superadmin and not self.visible_to_admins(claim):
                raise HubError(404, "not_found", "No such claim.")
            if claim.ended_at is not None:
                raise HubError(410, "claim_ended", f"The claim has ended ({claim.end_reason}).")
            conn.execute(
                "UPDATE claims SET ended_at = ?, end_reason = 'forced' WHERE id = ?",
                (int(self.clock()), claim.id),
            )
            records.append(self._record(claim, "claim.force_release", actor, reason))

    def live(self) -> list[Claim]:
        with self._txn() as (conn, records):
            self._expire_due(conn, records)
            return self._live(conn)

    def resources_doc(self) -> dict[str, Any]:
        """The ``GET /hub/resources`` document (contract §6.2), for every server.

        ``for_server`` cuts it down to what a user of one server may see.
        """
        with self._txn() as (conn, records):
            self._expire_due(conn, records)
            live = self._live(conn)
            nodes = {
                r["name"]: bool(r["available"])
                for r in conn.execute("SELECT name, available FROM nodes ORDER BY name")
            }
            stale = conn.execute(
                "SELECT value FROM meta WHERE key = 'nodes_stale_since'"
            ).fetchone()
        holders = {r: c for c in live for r in c.resources if r != "voicebots"}
        voicebots = {c.server: c for c in live if "voicebots" in c.resources}
        rows = [
            self._resource("voicebots", True, voicebots.get(server), server=server)
            for server in (self.settings.discord_guild_id, *self.settings.test_servers)
        ]
        ids = [f"overlay:{ch}" for ch in self.settings.channels]
        ids += [f"autostream:{ch}" for ch in self.settings.channels]
        ids.append("threeview")
        held_nodes = {r.split(":", 1)[1] for r in holders if r.startswith("pov-node:")}
        node_names = sorted({n for n, ok in nodes.items() if ok} | held_nodes)
        ids += [f"pov-node:{n}" for n in node_names]
        for rid in ids:
            available = (
                nodes.get(rid.split(":", 1)[1], False) if rid.startswith("pov-node:") else True
            )
            rows.append(self._resource(rid, available, holders.get(rid)))
        return {
            "channels": list(self.settings.channels),
            "resources": rows,
            "nodes_stale_since": None if stale is None else int(stale["value"]),
            "power": self.power_doc(),
            "server_time": int(self.clock()),
        }

    @staticmethod
    def _resource(rid: str, available: bool, holder: Claim | None, **extra: str) -> dict[str, Any]:
        return {
            "id": rid,
            "service": RESOURCE_SERVICE[kind_of(rid)],
            **extra,
            "available": available,
            "held_by": None
            if holder is None
            else {
                "claim_id": holder.id,
                "user_id": holder.user_id,
                "name": holder.name,
                "channel": holder.channel,
                "via": holder.via,
                "expires_at": holder.expires_at,
            },
        }


def for_server(doc: dict[str, Any], server: str) -> dict[str, Any]:
    """``doc`` without any trace of the other servers."""
    return dict(doc, resources=[r for r in doc["resources"] if r.get("server", server) == server])
