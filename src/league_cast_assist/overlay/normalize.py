"""The roster the overlay relay takes, from Riot's ``allgamedata``.

A port of ``normalize()`` in TATwitchHoverExtension's ``bridge.py``. The Twitch extension reads
this shape, so the output must stay the same: see ``tests/fixtures/overlay``. One difference: a
side without all of its roles stays in the game's own order instead of being sorted by name.
"""

from __future__ import annotations

from typing import Any

# Top to bottom, as the spectator HUD draws the players and the overlay places its hotspots.
POSITION_ORDER = {"TOP": 0, "JUNGLE": 1, "MIDDLE": 2, "BOTTOM": 3, "UTILITY": 4}

DISCONNECTED: dict[str, Any] = {
    "connected": False,
    "phase": "Disconnected",
    "gameTimeSeconds": None,
    "blue": [],
    "red": [],
}


def _role(player: dict[str, Any]) -> int:
    return POSITION_ORDER.get(str(player.get("position", "")).upper(), 99)


def roles_known(roster: dict[str, Any]) -> bool:
    """Whether the players are certainly in the order of the HUD's portraits."""
    return all(_role(player) < 99 for side in ("blue", "red") for player in roster[side])


def normalize(all_game_data: dict[str, Any]) -> dict[str, Any]:
    """``championName`` stays as the client says it; the overlay looks the names up itself."""
    players = all_game_data.get("allPlayers") or []
    teams: dict[str, list[dict[str, Any]]] = {"blue": [], "red": []}

    for side, riot_side in (("blue", "ORDER"), ("red", "CHAOS")):
        group = [p for p in players if str(p.get("team", "")).upper() == riot_side]
        if all(_role(player) < 99 for player in group):
            group.sort(key=_role)
        for index, player in enumerate(group[:5]):
            scores = player.get("scores") or {}
            teams[side].append(
                {
                    "slot": f"{side}-{index + 1}",
                    "displayName": player.get("riotId") or player.get("summonerName") or "Unknown",
                    "championName": player.get("championName"),
                    "position": player.get("position"),
                    "level": player.get("level"),
                    "kills": scores.get("kills"),
                    "deaths": scores.get("deaths"),
                    "assists": scores.get("assists"),
                    "creepScore": scores.get("creepScore"),
                    "wardScore": scores.get("wardScore"),
                    "isDead": player.get("isDead"),
                    "respawnTimer": player.get("respawnTimer"),
                }
            )

    game_data = all_game_data.get("gameData") or {}
    return {
        "connected": True,
        "phase": "InProgress",
        "gameTimeSeconds": game_data.get("gameTime"),
        "gameMode": game_data.get("gameMode"),
        "blue": teams["blue"],
        "red": teams["red"],
    }
