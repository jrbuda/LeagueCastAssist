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

import asyncio
import hashlib
import hmac
import json
import logging
import time
import uuid
from collections import OrderedDict, deque
from typing import Any

from league_cast_assist.telestrator.protocol import (
    MATCH_MIN_SECONDS,
    MATCH_STALE_SECONDS,
    MAX_CHAT_HISTORY,
    MAX_CHAT_LENGTH,
    MAX_LAYERS,
    MAX_LISTENERS,
    MAX_PRODUCERS,
    MAX_RECEIPTS,
    clean_age,
    clean_match,
    clean_team_names,
    new_layer,
    normalise_chat_target,
    normalise_chat_text,
    normalise_room,
)

LOGGER = logging.getLogger(__name__)

DEFAULT_LINGER_SECONDS = 90.0
# A viewer that takes this long to accept one picture is as good as gone.
VIEWER_SEND_SECONDS = 10.0
# How long the room waits for its viewers before it goes on without the slow ones.
VIEWER_PATIENCE_SECONDS = 0.02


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
        self.producers: dict[str, Any] = {}
        # Which person a connection belongs to, and whether they produce or cast.
        self.caster_people: dict[str, str] = {}
        self.producer_people: dict[str, str] = {}
        self.producer_roles: dict[str, str] = {}
        # Who got and saw each of the last messages; never the text.
        self.receipts: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.listeners: set[Any] = set()
        # Viewers still busy with the last picture, and which of those missed a newer one.
        self._sending: dict[Any, asyncio.Task[None]] = {}
        self._behind: set[Any] = set()
        # App instances a producer removed: their overlay would only reconnect.
        self.removed: set[str] = set()
        self._told_producers: list[tuple[Any, ...]] = []
        self.max_layers = max_layers
        self.max_producers = MAX_PRODUCERS
        self.max_listeners = max_listeners
        self.linger_seconds = linger_seconds
        self.created_at = time.monotonic()
        # Eviction is keyed on real activity (drawing or messages), not on
        # presence: a cast can sit between matches for a long time and the room
        # must survive it.
        self.last_draw = self.created_at
        # Only room-wide messages are kept: a direct note is delivered live and
        # deliberately not replayed to whoever joins later.
        self.messages: deque[dict[str, Any]] = deque(maxlen=MAX_CHAT_HISTORY)
        self._next_message_id = 1
        # IDs only need to be unique for this relay process; including a session
        # prefix means a relay restart cannot collide with messages the UI
        # already deduplicated from the previous process.
        self._message_session = uuid.uuid4().hex[:8]
        self._dirty = False
        # The newest match data somebody shared, and when it came in.
        self.match: dict[str, Any] | None = None
        self.match_at = 0.0

    # ── membership ─────────────────────────────────────────────────────────
    def touch(self) -> None:
        """Record real use of the room: a stroke, a join, or a message."""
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
        while (
            f"caster{index}" in self.layers
            or f"caster{index}" in self.casters
            or f"caster{index}" in self.producers
        ):
            index += 1
        return f"caster{index}"

    def name_is_free(self, name: str, person: str) -> bool:
        """Nobody else has this name, neither for drawing nor for messages."""
        for names, people in (
            (self.casters, self.caster_people),
            (self.producers, self.producer_people),
        ):
            if name in names and people[name] != person:
                return False
        return True

    def name_for(self, person: str, requested: str, kind: str, drawing: bool) -> str:
        """The one name of this person, for messages and for drawing."""
        other = self.producer_people if drawing else self.caster_people
        for name, owner in other.items():
            if owner == person:
                return name
        if not requested and kind == "caster":
            return self.next_caster_name()
        base = requested or "producer"
        name, index = base, 2
        while not self.name_is_free(name, person):
            ending = str(index)
            name, index = base[: 32 - len(ending)] + ending, index + 1
        return name

    def can_join(self, kind: str) -> bool:
        """Whether one more producer, or one more caster who only reads along, fits."""
        same = sum(1 for role in self.producer_roles.values() if role == kind)
        return same < (self.max_layers if kind == "caster" else self.max_producers)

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
        return not self.casters and not self.producers and not self.listeners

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

    def people(self) -> dict[str, dict[str, Any]]:
        """Everyone who can exchange messages. Drawing goes over a connection of its own."""
        return {
            self.producer_people[name]: {
                "name": name,
                "role": self.producer_roles[name],
                "socket": socket,
            }
            for name, socket in self.producers.items()
        }

    def peer_list(self) -> list[dict[str, str]]:
        """Everyone in the room who can exchange messages, in a stable order."""
        peers = [
            {"name": person["name"], "role": person["role"]} for person in self.people().values()
        ]
        return sorted(peers, key=lambda peer: (peer["role"], peer["name"]))

    def presence_payload(self) -> str:
        return json.dumps(
            {"type": "presence", "peers": self.peer_list()}, separators=(",", ":")
        )

    def history_payload(self) -> str:
        return json.dumps(
            {"type": "chat_history", "messages": list(self.messages)},
            separators=(",", ":"),
        )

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
        started = []
        for socket in list(self.listeners):
            if socket in self._sending:
                self._behind.add(socket)
                continue
            task = asyncio.create_task(self._send_picture(socket, message))
            self._sending[socket] = task
            started.append(task)
        if started:
            # One viewer on a bad connection must not hold up the others, or other rooms.
            await asyncio.wait(started, timeout=VIEWER_PATIENCE_SECONDS)

    async def _send_picture(self, socket: Any, message: str) -> None:
        """Send one viewer the picture, and after that the newest one it missed."""
        try:
            while True:
                await asyncio.wait_for(socket.send_str(message), VIEWER_SEND_SECONDS)
                if socket not in self._behind:
                    return
                self._behind.discard(socket)
                message = self.payload()
        except Exception:  # noqa: BLE001 - a dead viewer must not break the room
            self.listeners.discard(socket)
            transport = getattr(socket, "_req", None) and socket._req.transport
            if transport is not None:
                transport.abort()  # a polite close would wait for the same connection
        finally:
            self._behind.discard(socket)
            self._sending.pop(socket, None)

    async def tell_producers(self) -> None:
        """Send producers the layers when their list of commentators would change."""
        summary = [
            (name, layer["visible"], name in self.casters, len(layer["strokes"]))
            for name, layer in self.layers.items()
        ]
        if summary == self._told_producers:
            return
        self._told_producers = summary
        message = self.payload()
        for socket in list(self.producers.values()):
            try:
                await asyncio.wait_for(socket.send_str(message), 1.0)
            except Exception:  # noqa: BLE001 - a dead peer cleans up on its own
                LOGGER.debug("room %s: could not deliver layers", self.code, exc_info=True)

    async def broadcast_presence(self) -> None:
        """Tell everyone who else is in the room.

        Viewers are skipped: they are OBS pages, not people, and their only job
        is to render the drawing.
        """
        message = self.presence_payload()
        for socket in list(self.producers.values()):
            try:
                await socket.send_str(message)
            except Exception:  # noqa: BLE001 - a dead peer cleans up on its own
                LOGGER.debug("room %s: could not deliver presence", self.code, exc_info=True)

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
            socket = self.casters.pop(name, None)
            instance = self.instances.pop(name, "")
            self.caster_people.pop(name, None)
            if socket is not None and not socket.closed:
                self.removed.add(instance)
                # Not awaited: the other side may never answer.
                asyncio.create_task(
                    socket.close(code=4003, message=b"Removed by the producer")
                )
                await self.broadcast_presence()

        else:
            return f"unknown action: {action}"

        await self.broadcast()
        await self.tell_producers()
        return None

    async def handle_chat(self, data: dict[str, Any], sender: str) -> str | None:
        """Deliver one room message, returning an error only to the sender.

        A room-wide message is appended to the short replay history so a caster
        who reconnects still sees the last few calls. A direct message is
        deliberately not retained: it goes to the named peer and back to the
        sender, and nowhere else.
        """
        text = normalise_chat_text(data.get("text"))
        if text is None:
            return f"message must be 1-{MAX_CHAT_LENGTH} visible characters"

        target = normalise_chat_target(data.get("to"))
        if target is None:
            return "that recipient name is not valid"

        people = self.people()
        key = self.producer_people[sender]
        message = {
            "type": "chat",
            "id": f"{self._message_session}-{self._next_message_id}",
            "sender": sender,
            "role": people[key]["role"],
            "text": text,
            "to": target,
            "at": time.time(),
        }
        self._next_message_id += 1

        readers = {
            other: person
            for other, person in people.items()
            if other != key and (not target or person["name"] == target)
        }
        if target and not readers:
            return f"{target} is not in the room"
        if not target:
            self.messages.append(message)
        self.receipts[message["id"]] = {
            "sender": key,
            "readers": set(readers) if target else None,  # None: everyone in the room
            "people": sorted(person["name"] for person in readers.values()),
            "delivered": {},
            "seen": {},
        }
        while len(self.receipts) > MAX_RECEIPTS:
            self.receipts.popitem(last=False)

        self.touch()
        await self._send_all(
            [person["socket"] for person in [people[key], *readers.values()]], message
        )
        return None

    async def _send_all(self, sockets: list[Any], message: dict[str, Any]) -> None:
        payload = json.dumps(message, separators=(",", ":"))

        async def send(socket: Any) -> None:
            try:
                await asyncio.wait_for(socket.send_str(payload), 1.0)
            except Exception:  # noqa: BLE001 - a dead peer must not break the room
                LOGGER.debug("room %s: could not deliver %s", self.code, message["type"])

        # Side by side: one slow connection must not hold up the others.
        await asyncio.gather(*(send(socket) for socket in sockets))

    # ── delivered and seen ─────────────────────────────────────────────────
    async def handle_receipt(self, data: dict[str, Any], name: str) -> None:
        """Somebody's LCA got messages, or they looked at them. Only the sender hears it."""
        ids = data.get("ids")
        if not isinstance(ids, list) or len(ids) > MAX_RECEIPTS:
            return
        key = self.producer_people[name]
        news: dict[str, set[str]] = {}
        for message_id in ids:
            receipt = self.receipts.get(message_id) if isinstance(message_id, str) else None
            if receipt is None or key == receipt["sender"]:
                continue
            if receipt["readers"] is not None and key not in receipt["readers"]:
                continue  # a private message to somebody else
            before = len(receipt["delivered"]) + len(receipt["seen"])
            receipt["delivered"][key] = name
            if data.get("seen") is True:
                receipt["seen"][key] = name
            if len(receipt["delivered"]) + len(receipt["seen"]) != before:
                news.setdefault(receipt["sender"], set()).add(message_id)

        people = self.people()
        for sender, changed in news.items():
            if sender in people:
                await self._send_all(
                    [people[sender]["socket"]], self._receipts_message(sorted(changed))
                )

    def _receipts_message(self, ids: list[str]) -> dict[str, Any]:
        return {
            "type": "receipts",
            "items": {
                message_id: {
                    "people": self.receipts[message_id]["people"],
                    "delivered": sorted(self.receipts[message_id]["delivered"].values()),
                    "seen": sorted(self.receipts[message_id]["seen"].values()),
                }
                for message_id in ids
            },
        }

    def receipts_payload(self, name: str) -> str | None:
        """What became of somebody's messages while their connection was away."""
        key = self.producer_people[name]
        ids = [each for each, receipt in self.receipts.items() if receipt["sender"] == key]
        if not ids:
            return None
        return json.dumps(self._receipts_message(ids), separators=(",", ":"))

    # ── the producer's match ───────────────────────────────────────────────
    async def handle_match(self, data: dict[str, Any], sender: str) -> None:
        """Pass the match on to everyone else in the room.

        One person shares at a time. A producer (``lead``) takes over from somebody who
        only happens to spectate the same game too.
        """
        now = time.monotonic()
        lead = data.get("lead") is True
        current = self.match
        if current is not None and current["from"] != sender:
            fresh = now - self.match_at < MATCH_STALE_SECONDS
            if fresh and (current["lead"] or not lead):
                return
        elif current is not None and data.get("data") is not None:
            if now - self.match_at < MATCH_MIN_SECONDS:
                return

        message: dict[str, Any] = {"type": "match", "from": sender, "lead": lead, "data": None}
        if data.get("data") is None:
            if current is None or current["from"] != sender:
                return
            self.match = None
        else:
            match = clean_match(data["data"])
            if match is None:
                return
            message["data"] = match
            message["teams"] = clean_team_names(data.get("teams"))
            message["age"] = clean_age(data.get("age"))
            self.match, self.match_at = message, now

        self.touch()
        payload = json.dumps(message, separators=(",", ":"))
        others = [socket for name, socket in self.producers.items() if name != sender]
        # Side by side: one slow connection must not hold up the others.
        await asyncio.gather(*(self._send_match(socket, payload) for socket in others))

    async def _send_match(self, socket: Any, payload: str) -> None:
        try:
            await asyncio.wait_for(socket.send_str(payload), 1.0)
        except Exception:  # noqa: BLE001 - a dead peer cleans up on its own
            LOGGER.debug("room %s: could not deliver the match", self.code, exc_info=True)

    def match_payload(self) -> str | None:
        """The match for somebody who just joined."""
        waited = time.monotonic() - self.match_at
        if self.match is None or waited > MATCH_STALE_SECONDS:
            return None
        return json.dumps(
            {**self.match, "age": self.match["age"] + waited}, separators=(",", ":")
        )

    # ── lifecycle ──────────────────────────────────────────────────────────
    def attach_caster(
        self, name: str, socket: Any, person: str, instance: str = ""
    ) -> None:
        """Register (or take over) a commentator slot."""
        self.casters[name] = socket
        self.instances[name] = instance
        self.caster_people[name] = person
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
        self.caster_people.pop(name, None)
        layer = self.layers.get(name)
        if layer is not None:
            layer["expires_at"] = time.monotonic() + self.linger_seconds
        self.touch()
        return True

    def attach_producer(
        self, name: str, socket: Any, person: str, kind: str = "producer"
    ) -> None:
        """Register somebody's connection for messages and control commands."""
        self.producers[name] = socket
        self.producer_people[name] = person
        self.producer_roles[name] = kind
        self.touch()

    def detach_producer(self, name: str, socket: Any) -> bool:
        """Remove a producer only if this is still the owning socket."""
        if self.producers.get(name) is not socket:
            return False

        self.producers.pop(name, None)
        self.producer_people.pop(name, None)
        self.producer_roles.pop(name, None)
        if self.match is not None and self.match["from"] == name:
            self.match = None  # so that somebody else may share at once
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
            "producers": sorted(self.producers),
            "layers": len(self.layers),
            "listeners": len(self.listeners),
        }
