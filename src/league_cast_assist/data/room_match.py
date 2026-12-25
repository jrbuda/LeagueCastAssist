"""The match a producer shares with the room, for casters who do not spectate. No Qt."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from league_cast_assist.telestrator.protocol import clean_age, clean_match, clean_team_names

STALE_AFTER = 15.0  # seconds without news before the bar says so
GONE_AFTER = 60.0
KEEP = 150  # shares; one comes in every two seconds, and the longest delay is two minutes


@dataclass(frozen=True)
class SharedMatch:
    taken_at: float  # on this PC's clock
    sender: str
    lead: bool
    data: dict[str, Any]
    teams: dict[str, str]

    @property
    def game_time(self) -> float:
        return float(self.data["gameData"]["gameTime"])


class RoomMatch:
    """Filled by the room's thread, read by the one that polls the game and by the UI."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._shared: deque[SharedMatch] = deque(maxlen=KEEP)
        self.delay = 0.0  # seconds, for casters whose picture comes later than the data

    def put(self, message: dict[str, Any]) -> None:
        if message.get("data") is None:
            self.clear()
            return
        # Cleaned here too: the room server may be older, or somebody else's.
        data = clean_match(message["data"])
        if data is None:
            return
        shared = SharedMatch(
            self._clock() - clean_age(message.get("age")),
            str(message.get("from") or "")[:32],
            message.get("lead") is True,
            data,
            clean_team_names(message.get("teams")),
        )
        newest = self.newest
        if newest is not None:
            if newest.sender != shared.sender:
                self.clear()
            elif (
                shared.taken_at - newest.taken_at < 1.0 and shared.game_time == newest.game_time
            ):
                return  # sent twice, after a reconnect; two of them would look like a pause
        self._shared.append(shared)

    def clear(self) -> None:
        self._shared.clear()

    @property
    def newest(self) -> SharedMatch | None:
        try:
            shared = self._shared[-1]
        except IndexError:
            return None
        return shared if self._clock() - shared.taken_at < GONE_AFTER else None

    @property
    def fresh(self) -> bool:
        newest = self.newest
        return newest is not None and self._clock() - newest.taken_at < STALE_AFTER

    def to_show(self) -> SharedMatch | None:
        """The newest one that is old enough for this caster's picture."""
        if self.newest is None:
            return None
        until = self._clock() - self.delay
        return next((s for s in reversed(tuple(self._shared)) if s.taken_at <= until), None)

    def clock_shown(self) -> float | None:
        """What the producer's game clock showed ``delay`` ago: the match that is on the page."""
        shown = self.to_show()
        if shown is None:
            return None
        after = next((s for s in tuple(self._shared) if s.taken_at > shown.taken_at), None)
        if after is None:
            return self.clock_now()
        if after.game_time == shown.game_time:
            return shown.game_time
        return shown.game_time + self._clock() - self.delay - shown.taken_at

    @property
    def paused(self) -> bool:
        shared = tuple(self._shared)[-2:]
        return len(shared) == 2 and shared[0].game_time == shared[1].game_time

    def clock_now(self) -> float | None:
        """What the producer's game clock shows at this moment."""
        newest = self.newest
        if newest is None or not self.fresh:
            return None
        if self.paused:
            return newest.game_time
        return newest.game_time + self._clock() - newest.taken_at
