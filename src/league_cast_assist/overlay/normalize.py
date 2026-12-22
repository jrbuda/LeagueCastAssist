"""The roster the overlay relay takes, from Riot's ``allgamedata``.

A port of ``normalize()`` in TATwitchHoverExtension's ``bridge.py``. The Twitch extension reads
this shape, so the output must stay the same: see ``tests/fixtures/overlay``.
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


def normalize(all_game_data: dict[str, Any]) -> dict[str, Any]:
    """``championName`` stays as the client says it; the overlay looks the names up itself."""
    players = all_game_data.get("allPlayers") or []
    teams: dict[str, list[dict[str, Any]]] = {"blue": [], "red": []}

    for side, riot_side in (("blue", "ORDER"), ("red", "CHAOS")):
        group = [p for p in players if str(p.get("team", "")).upper() == riot_side]
        group.sort(
            key=lambda p: (
                POSITION_ORDER.get(str(p.get("position", "")).upper(), 99),
                str(p.get("riotId") or p.get("summonerName") or ""),
            )
        )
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
