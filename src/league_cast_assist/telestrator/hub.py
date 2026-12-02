"""Shared drawing state for one telestrator room.

The hub owns the authoritative layers and the connected peers. It never
touches HTTP or sockets directly: it is handed sockets that can ``send_str`` /
``send_json``, so the whole state machine is unit-testable without a network.

Concurrency model: every method runs on one asyncio event loop, so the hub
needs no locks. Two behaviours matter for production:

* **Coalesced broadcast.** A commentator publishes ~30 times a second; pushing
  a full snapshot to every viewer per message is wasteful. Callers mark the room
  dirty and a 30 Hz ticker flushes it once, so cost is bounded by wall clock
  rather than by how fast somebody can draw.
* **Disconnect linger.** A dropped socket is not proof the commentator is gone
  (Wi-Fi blip, Discord alt-tab). The layer is kept, marked disconnected, and
  only wiped after ``linger_seconds`` -- long enough for a reconnect to keep the
  drawing, short enough that a stale drawing cannot sit on air unwatched.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any

from league_cast_assist.telestrator.protocol import (
    MAX_LAYERS,
    MAX_LISTENERS,
    new_layer,
    normalise_room,
)

LOGGER = logging.getLogger(__name__)

DEFAULT_LINGER_SECONDS = 90.0


class TelestratorHub:
    def __init__(
        self,
        code: str = "",
        password: str = "",
        max_layers: int = MAX_LAYERS,
        max_listeners: int = MAX_LISTENERS,
        linger_seconds: float = DEFAULT_LINGER_SECONDS,
    ) -> None:
        self.code = normalise_room(code) or code
        # Only the digest is kept: a relay memory dump must not hand out the
        # room password. Empty means "open room".
        self.password_hash = self._hash_password(password)
        self.layers: dict[str, dict[str, Any]] = {}
        self.casters: dict[str, Any] = {}
        self.instances: dict[str, str] = {}
        self.listeners: set[Any] = set()
        self.max_layers = max_layers
        self.max_listeners = max_listeners
        self.linger_seconds = linger_seconds
        self.created_at = time.monotonic()
        # Eviction is keyed on drawing input, not on presence: a cast can sit
        # between matches for a long time and the room must survive it.
        self.last_draw = self.created_at
        self._dirty = False

    # ── membership ─────────────────────────────────────────────────────────
    def touch(self) -> None:
        """Record drawing input (the only thing that keeps a room alive)."""
        self.last_draw = time.monotonic()

    @staticmethod
    def _hash_password(password: str) -> str:
        if not password:
            return ""
        return hashlib.sha256(password.encode("utf-8")).hexdigest()

    @property
    def locked(self) -> bool:
        return bool(self.password_hash)

    def password_matches(self, password: str) -> bool:
        if not self.password_hash:
            return True
        return hmac.compare_digest(self.password_hash, self._hash_password(password))

    def next_caster_name(self) -> str:
        """First free ``casterN`` -- what a commentator gets when they type no name."""
        index = 1
        while f"caster{index}" in self.layers or f"caster{index}" in self.casters:
            index += 1
        return f"caster{index}"

    def can_add_caster(self, name: str) -> bool:
        return name in self.layers or len(self.layers) < self.max_layers

    def get_layer(self, name: str) -> dict[str, Any]:
        layer = self.layers.get(name)
        if layer is None:
            layer = new_layer()
            layer["expires_at"] = None
            self.layers[name] = layer
        return layer

    def is_empty(self) -> bool:
        return not self.casters and not self.listeners

    def idle_for(self) -> float:
        return time.monotonic() - self.last_draw

    def snapshot(self) -> dict[str, Any]:
        return {
            "type": "snapshot",
            "room": self.code,
            "layers": {
                name: {
                    "width": layer["width"],
                    "height": layer["height"],
                    "strokes": layer["strokes"],
                    "visible": layer["visible"],
                    "generation": layer["generation"],
                    "connected": name in self.casters,
                }
                for name, layer in self.layers.items()
            },
        }

    def payload(self) -> str:
        return json.dumps(self.snapshot(), separators=(",", ":"))

    def _has_audience(self) -> bool:
        return bool(self.listeners)

    # ── broadcasting ───────────────────────────────────────────────────────
    def request_broadcast(self) -> None:
        """Mark the room dirty; the room ticker flushes at most 30 times a second."""
        self._dirty = True

    async def flush(self) -> None:
        if not self._dirty:
            return
        self._dirty = False
        await self.broadcast()

    async def broadcast(self) -> None:
        self._dirty = False
        if not self._has_audience():
            return

        message = self.payload()
        dropped = []

        for socket in list(self.listeners):
            try:
                await socket.send_str(message)
            except Exception:  # noqa: BLE001 - a dead viewer must not break the room
                dropped.append(socket)

        for socket in dropped:
            self.listeners.discard(socket)

    # ── mutations ──────────────────────────────────────────────────────────
    async def clear_layer(self, name: str) -> None:
        layer = self.layers.get(name)
        if layer is None:
            return

        layer["strokes"] = []
        layer["generation"] += 1
        layer["expires_at"] = None

        socket = self.casters.get(name)
        if socket is not None and not socket.closed:
            try:
                await socket.send_json({"type": "clear", "generation": layer["generation"]})
            except Exception:  # noqa: BLE001 - the caster may be gone already
                LOGGER.debug("Could not deliver clear to %s", name, exc_info=True)

    async def set_visible(self, name: str, visible: bool) -> bool:
        layer = self.layers.get(name)
        if layer is None:
            return False
        layer["visible"] = visible
        return True

    async def handle_control(self, data: dict[str, Any]) -> str | None:
        """Apply a producer command, then push the new state to everyone.

        Returns an error string when the command was not understood, so the
        caller can tell the producer instead of silently doing nothing.
        """
        action = data.get("action")
        name = data.get("caster")
        self.touch()

        if action == "clear_all":
            for caster in list(self.layers):
                await self.clear_layer(caster)

        elif action == "clear_one":
            if not isinstance(name, str):
                return "clear_one needs a caster"
            await self.clear_layer(name)

        elif action == "set_visible":
            visible = data.get("visible")
            if not isinstance(name, str) or not isinstance(visible, bool):
                return "set_visible needs a caster and a boolean"
            if not await self.set_visible(name, visible):
                return f"no such caster: {name}"

        elif action == "remove":
            if not isinstance(name, str):
                return "remove needs a caster"
            self.layers.pop(name, None)
            self.casters.pop(name, None)

        else:
            return f"unknown action: {action}"

        await self.broadcast()
        return None

    # ── lifecycle ──────────────────────────────────────────────────────────
    def name_taken_by_other(self, name: str, instance: str) -> bool:
        """True when that name is live under a different client instance.

        A reconnect (same instance, new socket) may take the slot back; a second
        person typing the same display name may not, otherwise anyone with the
        room code could kick a commentator off air by copying their name.
        """
        if name not in self.casters:
            return False
        return self.instances.get(name, "") != instance

    def attach_caster(self, name: str, socket: Any, instance: str = "") -> None:
        """Register (or take over) a commentator slot."""
        self.casters[name] = socket
        self.instances[name] = instance
        layer = self.get_layer(name)
        layer["expires_at"] = None
        self.touch()

    def detach_caster(self, name: str, socket: Any) -> bool:
        """Mark a commentator offline but keep the drawing for the linger window.

        Only the owning socket may detach: a reconnect replaces the socket and
        the old connection's cleanup must not wipe the new owner's layer.
        """
        if self.casters.get(name) is not socket:
            return False

        self.casters.pop(name, None)
        self.instances.pop(name, None)
        layer = self.layers.get(name)
        if layer is not None:
            layer["expires_at"] = time.monotonic() + self.linger_seconds
        self.touch()
        return True

    def expire_layers(self) -> bool:
        """Forget layers whose commentator has been gone for the whole linger window.

        The row has to go, not just its strokes: a commentator who closed the
        overlay used to leave an "offline, 0 strokes" entry in the producer's
        list for the life of the room.
        """
        now = time.monotonic()
        expired = []

        for name, layer in self.layers.items():
            expires_at = layer.get("expires_at")
            if expires_at is not None and now >= expires_at and name not in self.casters:
                expired.append(name)

        for name in expired:
            self.layers.pop(name, None)
            self.instances.pop(name, None)
            LOGGER.info("room %s: %s did not return, layer removed", self.code, name)

        return bool(expired)

    def summary(self) -> dict[str, Any]:
        return {
            "room": self.code,
            "casters": sorted(self.casters),
            "layers": len(self.layers),
            "listeners": len(self.listeners),
        }
