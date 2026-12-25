"""Clients for the telestrator relay.

Two shapes, both used by the desktop app:

``StrokePublisher``
    A commentator pushing its canvas to the relay. It lives on its own thread
    with its own asyncio loop because the drawing happens on the Qt thread and
    must never block on the network. It publishes only when the drawing
    actually changed, and it honours the relay's generation counter so a
    producer "clear" cannot be undone by a late in-flight frame.

``ControlLink``
    The producer watching a room: it keeps a connection open, hands every
    snapshot to a callback, and exposes ``send`` for clear/hide commands. Both
    local (embedded relay) and remote rooms speak exactly the same protocol.
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import random
import threading
import uuid
from collections import deque
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import aiohttp

from league_cast_assist.telestrator.protocol import API_VERSION, normalise_room

LOGGER = logging.getLogger(__name__)

RECONNECT_SECONDS = 2.0
SEND_INTERVAL_SECONDS = 0.03
# The whole canvas is sent on each change. A full one is sent less often, so that it does
# not take more than about this many bytes a second (before compression to about a quarter).
SEND_BYTES_PER_SECOND = 1_000_000
HELLO_TIMEOUT_SECONDS = 10.0
REFUSED = "The room did not let you in: wrong password, or the producer removed you."


def build_url(server_url: str, **params: str) -> str:
    separator = "&" if "?" in server_url else "?"
    return server_url + separator + urlencode({k: v for k, v in params.items() if v})


class StrokePublisher:
    """Publish this client's strokes to the relay (thread + asyncio loop)."""

    def __init__(
        self,
        caster_id: str,
        server_url: str,
        room: str = "",
        password: str = "",
    ) -> None:
        self.caster_id = caster_id
        self.room = normalise_room(room) or room
        self._server_url = server_url
        self._password = password
        # Stable for this overlay process: a reconnect reclaims the same slot,
        # whereas a second person with the same name gets a conflict instead of
        # silently kicking them off air.
        self.instance = uuid.uuid4().hex
        self.url = build_url(
            server_url,
            role="caster",
            id=caster_id,
            room=self.room,
            password=password,
            instance=self.instance,
        )
        self.connected = False
        self.assigned_name = ""
        self.last_error = ""

        self._lock = threading.Lock()
        self._clear_requests: queue.Queue[int] = queue.Queue()
        self._chat_out: queue.Queue[str] = queue.Queue()
        # Worker-thread events for the Qt thread: chat, history and presence.
        # A short deque keeps a quiet overlay from growing without bound.
        self._events: deque[dict[str, Any]] = deque(maxlen=300)
        self._events_lock = threading.Lock()

        self._generation = 0
        self._waiting_for_clear = False

        self._fingerprint: str | None = None
        self._latest: str | None = None
        self._version = 0

        self._stop = threading.Event()
        self._stop_async: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = threading.Thread(
            target=self._thread_main, name="lca-telestrator-publish", daemon=True
        )

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        loop = self._loop
        event = self._stop_async
        if loop is not None and event is not None:
            loop.call_soon_threadsafe(event.set)
        if self._thread.is_alive():
            self._thread.join(3.0)

    async def _wait(self, seconds: float) -> None:
        """Sleep, but wake immediately when ``stop`` is called."""
        event = self._stop_async
        if event is None:
            await asyncio.sleep(seconds)
            return
        try:
            await asyncio.wait_for(event.wait(), timeout=seconds)
        except TimeoutError:
            pass

    # ── drawing thread API ─────────────────────────────────────────────────
    def publish(self, strokes: list[dict[str, Any]], width: int, height: int) -> None:
        """Called from the UI thread with the current canvas."""
        state: dict[str, Any] = {
            "type": "state",
            "width": width,
            "height": height,
            "strokes": strokes,
        }

        fingerprint = json.dumps(state, separators=(",", ":"))

        with self._lock:
            if self._waiting_for_clear or fingerprint == self._fingerprint:
                return

            self._fingerprint = fingerprint
            state["generation"] = self._generation
            self._latest = json.dumps(state, separators=(",", ":"))
            self._version += 1

    def drain_clears(self) -> list[int]:
        """Clear commands received from the producer, for the UI thread."""
        requests = []
        while True:
            try:
                requests.append(self._clear_requests.get_nowait())
            except queue.Empty:
                return requests

    def clear_completed(self, generation: int) -> None:
        """Called after the UI thread has actually wiped its canvas."""
        with self._lock:
            if generation != self._generation:
                return
            self._waiting_for_clear = False
            self._fingerprint = None
            self._latest = None
            self._version += 1

    def drain_events(self) -> list[dict[str, Any]]:
        """Return chat/presence events received since the last call."""
        with self._events_lock:
            events = list(self._events)
            self._events.clear()
        return events

    def send_chat(self, text: str, to: str = "") -> bool:
        """Queue a room message; ``False`` means the relay is not connected."""
        if not self.connected:
            return False
        self._chat_out.put(
            json.dumps({"type": "chat", "text": text, "to": to}, separators=(",", ":"))
        )
        return True

    def _push_event(self, event: dict[str, Any]) -> None:
        with self._events_lock:
            self._events.append(event)

    # ── networking ─────────────────────────────────────────────────────────
    def _adopt_generation(self, generation: int) -> None:
        with self._lock:
            if generation == self._generation:
                return
            self._generation = generation
            self._waiting_for_clear = True
            self._latest = None
            self._fingerprint = None
            self._version += 1

        self._clear_requests.put(generation)

    async def _sender(self, socket: aiohttp.ClientWebSocketResponse) -> None:
        last_version = -1

        while not self._stop.is_set():
            while True:
                try:
                    chatter = self._chat_out.get_nowait()
                except queue.Empty:
                    break
                await socket.send_str(chatter)

            with self._lock:
                version = self._version
                payload = None if self._waiting_for_clear else self._latest

            pause = SEND_INTERVAL_SECONDS
            if payload is not None and version != last_version:
                await socket.send_str(payload)
                last_version = version
                pause = max(pause, len(payload) / SEND_BYTES_PER_SECOND)

            await asyncio.sleep(pause)

    async def _receiver(self, socket: aiohttp.ClientWebSocketResponse) -> None:
        async for message in socket:
            if message.type != aiohttp.WSMsgType.TEXT:
                continue

            try:
                data = json.loads(message.data)
            except ValueError:
                continue

            if not isinstance(data, dict):
                continue

            if data.get("type") == "error":
                self.last_error = str(data.get("detail") or "the relay rejected a frame")
                LOGGER.warning("[%s] relay rejected a frame: %s", self.caster_id, self.last_error)
                continue

            if data.get("type") == "clear":
                generation = data.get("generation")
                if isinstance(generation, int):
                    self._adopt_generation(generation)
                continue

            if data.get("type") in {"chat", "chat_history", "presence"}:
                self._push_event(data)

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                timeout = aiohttp.ClientTimeout(total=None)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.ws_connect(self.url, heartbeat=20, compress=15) as socket:
                        hello = await socket.receive_json(timeout=HELLO_TIMEOUT_SECONDS)

                        if hello.get("type") != "hello":
                            raise RuntimeError("invalid server handshake")

                        api = hello.get("api", 0)
                        if api != API_VERSION:
                            LOGGER.warning(
                                "[%s] relay speaks protocol %s, this build speaks %s; "
                                "settings or drawings may be misread",
                                self.caster_id,
                                api,
                                API_VERSION,
                            )

                        self.assigned_name = str(hello.get("caster") or self.caster_id)
                        if self.assigned_name and not self.caster_id:
                            # The relay named us caster1/caster2. Keep that name
                            # on every reconnect instead of asking to be
                            # renumbered (which could shift after a blip).
                            self.url = build_url(
                                self._server_url,
                                role="caster",
                                id=self.assigned_name,
                                room=self.room,
                                password=self._password,
                                instance=self.instance,
                            )
                        self._adopt_generation(int(hello.get("generation", 0)))
                        self.connected = True
                        self.last_error = ""
                        LOGGER.info("[%s] connected to the telestrator relay", self.caster_id)

                        sender = asyncio.create_task(self._sender(socket))
                        receiver = asyncio.create_task(self._receiver(socket))

                        done, pending = await asyncio.wait(
                            [sender, receiver], return_when=asyncio.FIRST_COMPLETED
                        )
                        for task in pending:
                            task.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                        self.connected = False
                        for task in done:
                            task.result()

            except aiohttp.WSServerHandshakeError as error:
                self.connected = False
                if error.status == 403:
                    self.last_error = REFUSED
                elif error.status == 409:
                    self.last_error = "That display name is already in this room"
                else:
                    self.last_error = f"Relay refused the connection ({error.status})"

                if error.status in (403, 409):
                    LOGGER.error("[%s] %s", self.caster_id, self.last_error)
                    return
                LOGGER.warning("[%s] telestrator link down: %s", self.caster_id, error)

            except Exception as error:  # noqa: BLE001 - keep retrying forever
                self.connected = False
                LOGGER.warning("[%s] telestrator link down: %s", self.caster_id, error)

            if self._stop.is_set():
                break
            # Jitter so every commentator's overlay does not retry in lockstep.
            await self._wait(RECONNECT_SECONDS + random.uniform(0, 1.5))

    def _thread_main(self) -> None:
        self._stop_async = asyncio.Event()
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._run())
        except Exception:  # noqa: BLE001 - a dead publisher must not kill the app
            LOGGER.exception("telestrator publisher stopped")
        finally:
            self._loop.close()
            self._loop = None


class ControlLink:
    """Producer/caster room channel: control commands plus room messages.

    The desktop app keeps this connection open after joining a room, so a
    producer or commentator can exchange messages even while they are not
    drawing. The drawing publisher has its own socket for strokes; both are
    peers of the same room.
    """

    def __init__(
        self,
        server_url: str,
        room: str = "",
        password: str = "",
        display_name: str = "",
        on_snapshot: Callable[[dict[str, Any]], None] | None = None,
        on_status: Callable[[bool], None] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_match: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.room = normalise_room(room) or room
        self._server_url = server_url
        self._password = password
        self._requested_name = display_name.strip()
        self.instance = uuid.uuid4().hex
        self.url = build_url(
            server_url,
            role="control",
            room=self.room,
            password=password,
            id=display_name.strip(),
            instance=self.instance,
        )
        self.connected = False
        self.last_error = ""
        # True once the room has refused us and no further attempt is made.
        self.gave_up = False
        self.assigned_name = display_name.strip()
        self._on_snapshot = on_snapshot
        self._on_status = on_status
        self._on_event = on_event
        # Called in this link's thread, because the clock in it must not wait for the UI.
        self._on_match = on_match
        # False with a room server from before match data could be shared.
        self.shares_match = False

        self._stop = threading.Event()
        self._stop_async: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._socket: aiohttp.ClientWebSocketResponse | None = None
        self._thread = threading.Thread(
            target=self._thread_main, name="lca-telestrator-control", daemon=True
        )

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        loop = self._loop
        event = self._stop_async
        if loop is not None and event is not None:
            loop.call_soon_threadsafe(event.set)
        if loop is not None and self._socket is not None:
            asyncio.run_coroutine_threadsafe(self._socket.close(), loop)
        if self._thread.is_alive():
            self._thread.join(3.0)

    async def _wait(self, seconds: float) -> None:
        event = self._stop_async
        if event is None:
            await asyncio.sleep(seconds)
            return
        try:
            await asyncio.wait_for(event.wait(), timeout=seconds)
        except TimeoutError:
            pass

    def send(self, action: str, **properties: Any) -> None:
        loop = self._loop
        if loop is None or self._socket is None:
            return

        message = json.dumps({"type": "control", "action": action, **properties})
        asyncio.run_coroutine_threadsafe(self._socket.send_str(message), loop)

    def send_chat(self, text: str, to: str = "") -> bool:
        """Send a room message from the Qt thread; ``False`` when not connected."""
        loop = self._loop
        socket = self._socket
        if loop is None or socket is None or not self.connected:
            return False

        message = json.dumps({"type": "chat", "text": text, "to": to})
        asyncio.run_coroutine_threadsafe(socket.send_str(message), loop)
        return True

    def send_match(self, message: dict[str, Any]) -> bool:
        """Share the match with the room; ``False`` when that is not possible now."""
        loop, socket = self._loop, self._socket
        if loop is None or socket is None or not self.connected or not self.shares_match:
            return False
        text = json.dumps({**message, "type": "match"}, separators=(",", ":"))
        asyncio.run_coroutine_threadsafe(socket.send_str(text), loop)
        return True

    def _event(self, data: dict[str, Any]) -> None:
        if self._on_event is not None:
            self._on_event(data)

    def _status(self, connected: bool) -> None:
        if self._on_status is not None:
            self._on_status(connected)

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                timeout = aiohttp.ClientTimeout(total=None)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.ws_connect(self.url, heartbeat=20, compress=15) as socket:
                        self._socket = socket
                        self.connected = True
                        self._status(True)

                        async for message in socket:
                            if message.type != aiohttp.WSMsgType.TEXT:
                                continue

                            try:
                                data = json.loads(message.data)
                            except ValueError:
                                continue

                            if isinstance(data, dict) and data.get("type") == "error":
                                self.last_error = str(data.get("detail") or "command failed")
                                LOGGER.warning("telestrator relay: %s", self.last_error)
                                self._event(
                                    {"type": "error", "detail": self.last_error}
                                )
                                continue

                            if not isinstance(data, dict):
                                continue

                            kind = data.get("type")
                            if kind == "match":
                                if self._on_match is not None:
                                    self._on_match(data)
                                continue
                            if kind == "hello":
                                self.shares_match = "match" in (data.get("features") or [])
                                self.assigned_name = str(
                                    data.get("producer") or self.assigned_name
                                )
                                if (
                                    self.assigned_name
                                    and self.assigned_name != self._requested_name
                                ):
                                    # Preserve the relay-assigned name across
                                    # reconnects; otherwise a blank-name producer
                                    # would climb producer1 -> producer2 -> ...
                                    self._requested_name = self.assigned_name
                                    self.url = build_url(
                                        self._server_url,
                                        role="control",
                                        room=self.room,
                                        password=self._password,
                                        id=self._requested_name,
                                        instance=self.instance,
                                    )
                                continue
                            if kind in {"chat", "chat_history", "presence"}:
                                self._event(data)
                                continue
                            if kind == "snapshot" and self._on_snapshot is not None:
                                self._on_snapshot(data)

            except aiohttp.WSServerHandshakeError as error:
                if error.status == 403:
                    self.last_error = REFUSED
                else:
                    self.last_error = f"Relay refused the connection ({error.status})"

                if error.status in (403, 409):
                    LOGGER.error("telestrator control link: %s", self.last_error)
                    self._socket = None
                    self.connected = False
                    self.gave_up = True
                    self._status(False)
                    return
                LOGGER.debug("telestrator control link down: %s", error)

            except Exception as error:  # noqa: BLE001 - reconnect on the next loop
                LOGGER.debug("telestrator control link down: %s", error)

            self._socket = None
            self.connected = False
            self._status(False)

            if self._stop.is_set():
                break
            await self._wait(RECONNECT_SECONDS + random.uniform(0, 1.5))

    def _thread_main(self) -> None:
        self._stop_async = asyncio.Event()
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._run())
        except Exception:  # noqa: BLE001 - the UI reports its own state
            LOGGER.exception("telestrator control link stopped")
        finally:
            self._loop.close()
            self._loop = None
