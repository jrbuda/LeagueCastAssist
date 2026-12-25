"""The sign-in gate (contract §2.3): what a user may do on each Discord server.

The Archives (the hub's own server) goes by tiers. A test server goes by the tester
list only, and is looked at only for testers and superadmins, so everyone else is
handled exactly as if test servers did not exist.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

from .discord_api import DiscordClient, DiscordError, Member
from .grants import GrantStore
from .permissions import TIER_SCOPES
from .testers import TesterStore, tester_scopes
from .tiers import TierStore

log = logging.getLogger("lca.hub")

CACHE_SECONDS = 60
# While Discord does not answer, somebody already signed in keeps what their last lookup
# gave them for this long. Nobody new gets in.
OUTAGE_SECONDS = 60 * 60

NOT_MEMBER = "not_member"
NO_TIER = "no_tier"

REASONS = {
    NOT_MEMBER: "not a member of The Archives",
    NO_TIER: "no LCA access for your roles",
}


class GateRefused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(REASONS[reason])
        self.reason = reason


@dataclass(frozen=True)
class Access:
    server: str
    tier: str
    scopes: tuple[str, ...]


@dataclass(frozen=True)
class AccessList:
    """Every server the user may use, The Archives first; never empty."""

    servers: tuple[Access, ...]
    unknown: frozenset[str]  # test servers Discord did not answer for

    def on(self, server: str) -> Access | None:
        return next((a for a in self.servers if a.server == server), None)


class Gate:
    def __init__(
        self,
        discord: DiscordClient,
        tiers: TierStore,
        testers: TesterStore,
        grants: GrantStore,
        clock: Callable[[], float],
    ) -> None:
        self.discord = discord
        self.tiers = tiers
        self.testers = testers
        self.grants = grants
        self.settings = tiers.settings
        self.clock = clock
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str], tuple[float, Member | None]] = {}

    def _member(self, server: str, user_id: str, signed_in: bool) -> Member | None:
        now = self.clock()
        key = (server, user_id)
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and now - hit[0] < CACHE_SECONDS:
                return hit[1]
        try:
            member = self.discord.member(user_id, server)
        except DiscordError as exc:
            if signed_in and hit is not None and hit[1] and now - hit[0] < OUTAGE_SECONDS:
                log.warning("using the last known roles of %s: %s", user_id, exc)
                return hit[1]
            raise
        with self._lock:
            self._cache[key] = (now, member)
        return member

    def name_of(self, user_id: str) -> str:
        """The user's name from the last lookup, or an empty string. Never calls Discord."""
        with self._lock:
            for server in (self.settings.discord_guild_id, *self.settings.test_servers):
                hit = self._cache.get((server, user_id))
                if hit is not None and hit[1] is not None:
                    return hit[1].name
        return ""

    def _home(self, user_id: str, signed_in: bool) -> Access | str:
        """Access on The Archives, or the reason there is none."""
        home = self.settings.discord_guild_id
        member = self._member(home, user_id, signed_in)
        if member is None:
            return NOT_MEMBER
        tier = self.tiers.resolve(user_id, member.roles)
        if tier == "none":
            return NO_TIER
        scopes = TIER_SCOPES[tier]
        if tier == "producer":  # nobody else gains from a grant
            scopes += self.grants.resolve(user_id, member.roles)
        return Access(home, tier, scopes)

    def _test(self, server: str, user_id: str, signed_in: bool) -> Access | None:
        superadmin = user_id in self.settings.superadmins
        shared = self.testers.get(server, user_id)
        if not superadmin and shared is None:
            return None  # without asking Discord
        if self._member(server, user_id, signed_in) is None:
            return None
        if superadmin:
            return Access(server, "admin", TIER_SCOPES["admin"])
        return Access(server, "producer", tester_scopes(bool(shared)))

    def accesses(self, user_id: str, *, signed_in: bool = False) -> AccessList:
        """Everything the user may use, or raise ``GateRefused`` / ``DiscordError``.

        ``signed_in``: the caller has been let in before, so a Discord outage does not
        have to end what they are doing.
        """
        home = self._home(user_id, signed_in)
        found = [home] if isinstance(home, Access) else []
        unknown: set[str] = set()
        failure: DiscordError | None = None
        for server in self.settings.test_servers:
            try:
                access = self._test(server, user_id, signed_in)
            except DiscordError as exc:
                # A test server must never stand in the way of using The Archives.
                log.warning("test server %s lookup failed: %s", server, exc)
                unknown.add(server)
                failure = exc
                continue
            if access is not None:
                found.append(access)
        if not found:
            if failure is not None:
                raise failure
            raise GateRefused(str(home))
        return AccessList(tuple(found), frozenset(unknown))

    def check(self, user_id: str) -> Access:
        """The user's access on their default server, or raise ``GateRefused``."""
        return self.accesses(user_id).servers[0]

    def is_admin(self, user_id: str) -> bool:
        """Whether the user is an admin of The Archives now, whatever their token says."""
        if user_id in self.settings.superadmins:
            return True
        try:
            access = self.accesses(user_id, signed_in=True).on(self.settings.discord_guild_id)
        except GateRefused:
            return False
        return access is not None and access.tier == "admin"
