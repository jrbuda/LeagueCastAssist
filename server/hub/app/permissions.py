"""Scopes and tiers (contract §4.1, §4.2)."""

from __future__ import annotations

ALL_SCOPES: tuple[str, ...] = (
    "hub:claim",
    "hub:admin",
    "voicebots:view",
    "voicebots:start",
    "voicebots:stop",
    "voicebots:mute",
    "voicebots:delay",
    "voicebots:reset",
    "voicebots:channels",
    "voicebots:admin",
    "overlay:view",
    "overlay:publish",
    "leaguestream:view",
    "leaguestream:solo",
    "leaguestream:pov",
    "leaguestream:replay",
    "media:read",
)

TIERS: tuple[str, ...] = ("none", "viewer", "producer", "admin")
TIER_RANK = {tier: rank for rank, tier in enumerate(TIERS)}

# Automation: not in the producer tier, given one by one (contract §4.3).
GRANTABLE_SCOPES: tuple[str, ...] = ("leaguestream:solo", "leaguestream:replay")

TIER_SCOPES: dict[str, tuple[str, ...]] = {
    "none": (),
    "viewer": tuple(s for s in ALL_SCOPES if s.endswith(":view") or s == "media:read"),
    "producer": tuple(
        s for s in ALL_SCOPES if s not in ("hub:admin", "voicebots:admin", *GRANTABLE_SCOPES)
    ),
    "admin": ALL_SCOPES,
}


# Scopes for resources that exist once and serve real broadcasts (contract §4.4, §5.2).
SHARED_SCOPES: tuple[str, ...] = (
    "overlay:publish",
    "leaguestream:solo",
    "leaguestream:pov",
    "leaguestream:replay",
)


def highest(tiers: list[str]) -> str:
    """The highest of ``tiers``, or ``none`` for an empty list."""
    return max(tiers, key=TIER_RANK.__getitem__, default="none")
