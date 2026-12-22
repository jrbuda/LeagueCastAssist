"""Reading the live and the spectator game clock at the same instant. No Qt."""

from __future__ import annotations

import re

from league_cast_assist.models import MatchState

DAY = 24 * 3600
REWIND = 30.0  # seconds the game time must fall back by to mean a new game
FRESH_FOR = 10.0  # seconds without an answer from the game client before it counts as gone

_CLOCK = re.compile(r"(?:([0-9]{1,2}):([0-9]{2})|([0-9]{1,3})):([0-9]{2})")


def parse_clock(text: str) -> int:
    """Seconds of ``m:ss``, ``mm:ss`` or ``h:mm:ss``. ValueError for anything else."""
    match = _CLOCK.fullmatch(text.strip())
    if match is None:
        raise ValueError("Type the live clock as minutes and seconds, like 12:34.")
    hours, minutes = int(match[1] or 0), int(match[2] or match[3])
    seconds = int(match[4])
    if seconds >= 60 or (match[1] and minutes >= 60):
        raise ValueError("That is not a clock: 59 is the most a part after a colon can be.")
    total = hours * 3600 + minutes * 60 + seconds
    if total >= DAY:
        raise ValueError("That is a day or more, so it cannot be a game clock.")
    return total


def format_clock(seconds: float) -> str:
    minutes, rest = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{rest:02}" if hours else f"{minutes}:{rest:02}"


def spectator_seconds(game_time: float, polled_at: float, now: float) -> float:
    """The game client's clock now, from what it said at ``polled_at``."""
    return game_time + (now - polled_at)


class SpectatorClock:
    """Follows the game client's clock and notices when it moves to another game."""

    def __init__(self) -> None:
        self._game_time: float | None = None
        self._polled_at = 0.0
        self._paused = False
        self._players: frozenset[tuple[str, str | None]] = frozenset()

    def update(self, state: MatchState) -> bool:
        """True when this is another game than last time, or the same one from the start."""
        game_time, polled_at = state.game_time_seconds, state.game_time_polled_at
        if state.source == "debug" or game_time is None or polled_at is None:
            return False
        if self._game_time is not None and polled_at == self._polled_at:
            return False  # nothing new from the game client
        players = frozenset((p.stable_key, p.champion_name) for p in state.players)
        before, self._game_time = self._game_time, game_time
        self._polled_at, self._paused = polled_at, state.game_stalled
        # Fewer than half in common, so one late or renamed player is not another game.
        known = self._players
        others = bool(known and players) and 2 * len(known & players) < min(
            len(known), len(players)
        )
        self._players = players or known
        return before is not None and (game_time < before - REWIND or others)

    def seconds(self, now: float) -> float | None:
        """None while no game is running."""
        if self._game_time is None or now - self._polled_at > FRESH_FOR:
            return None
        if self._paused:
            return self._game_time
        return spectator_seconds(self._game_time, self._polled_at, now)
