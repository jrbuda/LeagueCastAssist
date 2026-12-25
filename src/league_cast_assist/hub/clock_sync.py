"""Reading the live and the spectator game clock at the same instant. No Qt."""

from __future__ import annotations

import re

from league_cast_assist.models import MatchState

DAY = 24 * 3600
FRESH_FOR = 10.0  # seconds without an answer from the game client before its clock is not shown
CLOSED_FOR = 30.0  # seconds without an answer that mean the game client was closed
DRIFT = 3.0  # seconds the spectator clock may be off its course before a new sync is due

_CLOCK = re.compile(r"(?:([0-9]{1,2}):([0-9]{2})|([0-9]{1,3})):([0-9]{2})")

# A simulation, or a match the producer shares: neither is a spectator game here.
NOT_THIS_PC = ("debug", "room")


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


def clock_report(state: MatchState, now: float, trim: float) -> dict[str, float] | None:
    """What the three-lane view needs to match this PC's game (contract §11.3).

    None without a running game, or while the League client does not say which match it is.
    """
    game_time, polled_at = state.game_time_seconds, state.game_time_polled_at
    if state.source in NOT_THIS_PC or state.match_id is None:
        return None
    if game_time is None or polled_at is None:
        return None
    age = now - polled_at
    if age > FRESH_FOR:
        return None
    if state.game_stalled:
        age = 0.0  # a paused clock still shows what it showed
    return {
        "match_id": state.match_id,
        "game_time": round(max(0.0, game_time), 3),
        "age_ms": round(max(0.0, age) * 1000),
        "trim": trim,
    }


class SpectatorClock:
    """Follows the game client's clock and notices when it moves to another game."""

    def __init__(self) -> None:
        self._game_time: float | None = None
        self._polled_at = 0.0
        self._paused = False
        self._players: frozenset[tuple[str, str | None]] = frozenset()
        self._match_id: int | None = None  # the last one the League client gave
        self._synced: tuple[float, float] | None = None  # the clock, and when it was read

    def update(self, state: MatchState) -> bool:
        """True when this is another game than last time.

        The match ID decides. Without one it takes other players or champions, or a game
        client that was closed and came back earlier in the game (a remake can have the same
        draft). Going back in time is not enough: a producer may rewind to watch again.
        """
        game_time, polled_at = state.game_time_seconds, state.game_time_polled_at
        if state.source in NOT_THIS_PC or game_time is None or polled_at is None:
            return False
        if self._game_time is not None and polled_at == self._polled_at:
            return False  # nothing new from the game client
        players = frozenset((p.stable_key, p.champion_name) for p in state.players)
        before, self._game_time = self._game_time, game_time
        reopened = polled_at - self._polled_at > CLOSED_FOR
        self._polled_at, self._paused = polled_at, state.game_stalled
        # Fewer than half in common, so one late or renamed player is not another game.
        known = self._players
        others = bool(known and players) and 2 * len(known & players) < min(
            len(known), len(players)
        )
        self._players = players or known
        match_id, known_id = state.match_id, self._match_id
        if match_id is not None and known_id is not None:
            new = match_id != known_id
        else:
            new = before is not None and (others or (reopened and game_time < before))
        # A new game without an ID yet: when it comes, it is not another new game.
        self._match_id = match_id if match_id is not None or new else known_id
        if new:
            self._synced = None
        return new

    @property
    def paused(self) -> bool:
        return self._paused

    def mark_synced(self, spectator: float | None, at: float = 0.0) -> None:
        """The delay was set from this reading. None: there is no sync to compare with."""
        self._synced = None if spectator is None else (spectator, at)

    def drift(self, now: float) -> float:
        """How far the clock is from where the last sync says it should be, or 0.

        A pause leaves it behind and a rewind moves it; going back to the same place
        brings it back to 0.
        """
        seconds = self.seconds(now)
        if self._synced is None or seconds is None:
            return 0.0
        spectator, at = self._synced
        off = seconds - spectator_seconds(spectator, at, now)
        return off if abs(off) > DRIFT else 0.0

    def seconds(self, now: float) -> float | None:
        """None while no game is running."""
        if self._game_time is None or now - self._polled_at > FRESH_FOR:
            return None
        if self._paused:
            return self._game_time
        return spectator_seconds(self._game_time, self._polled_at, now)
