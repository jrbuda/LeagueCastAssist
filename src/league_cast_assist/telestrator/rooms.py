"""Room registry for the telestrator relay.

One relay hosts every room: a producer types a code, their commentators type the
same code, and they meet. Codes are cheap and anonymous, so the registry is
bounded on both ends -- a maximum number of live rooms, and eviction of rooms
that have been empty longer than the idle grace period (a browser refresh must
not lose a drawing, but a forgotten room must not live forever).
"""

from __future__ import annotations

import logging
from typing import Any

from league_cast_assist.telestrator.hub import TelestratorHub
from league_cast_assist.telestrator.protocol import (
    MAX_LAYERS,
    MAX_LISTENERS,
    MAX_ROOMS,
    ROOM_IDLE_SECONDS,
)

LOGGER = logging.getLogger(__name__)


class RoomRegistry:
    def __init__(
        self,
        max_rooms: int = MAX_ROOMS,
        idle_seconds: float = ROOM_IDLE_SECONDS,
        linger_seconds: float = 90.0,
    ) -> None:
        self.rooms: dict[str, TelestratorHub] = {}
        self.max_rooms = max_rooms
        self.idle_seconds = idle_seconds
        self.linger_seconds = linger_seconds

    def get(self, code: str, password: str = "") -> TelestratorHub | None:
        """Return the room, creating it (with ``password``) if there is capacity."""
        room = self.rooms.get(code)
        if room is not None:
            room.touch()
            return room

        if len(self.rooms) >= self.max_rooms:
            # Try to reclaim before refusing: an empty room older than a minute
            # is almost certainly abandoned.
            self.evict_idle(min_idle=60.0)
            if len(self.rooms) >= self.max_rooms:
                LOGGER.warning("room cap reached (%d), refusing %s", self.max_rooms, code)
                return None

        room = TelestratorHub(
            code=code,
            password=password,
            max_layers=MAX_LAYERS,
            max_listeners=MAX_LISTENERS,
            linger_seconds=self.linger_seconds,
        )
        self.rooms[code] = room
        LOGGER.info("room %s created (%d live)", code, len(self.rooms))
        return room

    def evict_idle(self, min_idle: float | None = None) -> int:
        """Drop empty rooms that have been quiet long enough."""
        threshold = self.idle_seconds if min_idle is None else min_idle
        dropped = [
            code
            for code, room in self.rooms.items()
            if room.is_empty() and room.idle_for() >= threshold
        ]

        for code in dropped:
            del self.rooms[code]
            LOGGER.info("room %s evicted after %.0fs idle", code, threshold)

        return len(dropped)

    def rooms_list(self) -> list[TelestratorHub]:
        return list(self.rooms.values())

    def summary(self) -> dict[str, Any]:
        return {
            "rooms": len(self.rooms),
            "max_rooms": self.max_rooms,
            "casters": sum(len(room.casters) for room in self.rooms.values()),
            "producers": sum(len(room.producers) for room in self.rooms.values()),
            "listeners": sum(len(room.listeners) for room in self.rooms.values()),
        }
