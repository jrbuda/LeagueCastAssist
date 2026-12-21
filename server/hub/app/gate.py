"""The sign-in gate (contract §2.3): guild member with a tier other than ``none``."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass

from .discord_api import DiscordClient, Member
from .permissions import TIER_SCOPES
from .tiers import TierStore

CACHE_SECONDS = 60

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
    tier: str
    scopes: tuple[str, ...]


class Gate:
    def __init__(
        self, discord: DiscordClient, tiers: TierStore, clock: Callable[[], float]
    ) -> None:
        self.discord = discord
        self.tiers = tiers
        self.clock = clock
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, Member | None]] = {}

    def _member(self, user_id: str) -> Member | None:
        now = self.clock()
        with self._lock:
            hit = self._cache.get(user_id)
            if hit is not None and now - hit[0] < CACHE_SECONDS:
                return hit[1]
        member = self.discord.member(user_id)  # DiscordError propagates
        with self._lock:
            self._cache[user_id] = (now, member)
        return member

    def name_of(self, user_id: str) -> str:
        """The user's name from the last lookup, or an empty string. Never calls Discord."""
        with self._lock:
            hit = self._cache.get(user_id)
        return hit[1].name if hit is not None and hit[1] is not None else ""

    def check(self, user_id: str) -> Access:
        """Return the user's access or raise ``GateRefused``."""
        member = self._member(user_id)
        if member is None:
            raise GateRefused(NOT_MEMBER)
        tier = self.tiers.resolve(user_id, member.roles)
        if tier == "none":
            raise GateRefused(NO_TIER)
        return Access(tier=tier, scopes=TIER_SCOPES[tier])
