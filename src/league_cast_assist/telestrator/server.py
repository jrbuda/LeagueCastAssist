"""HTTP/WebSocket relay for the shared telestrator.

One process serves every room:

* ``/overlay``  a transparent page for an OBS Browser Source
* ``/control``  a producer page listing commentators and their layers
* ``/ws``       the WebSocket every page and every drawing client uses
* ``/health``   room/peer counts for uptime checks

It runs as a systemd unit behind Apache for remote commentators
(``lca.budaslounge.com/telestrator``). The desktop app only ever talks to that
hosted relay; ``RelayServer`` below exists so the test suite can run a real
server in-process, not as a product feature.

A room is just a code two people type. Whoever hosts picks it, the cast types
the same one, and the relay puts them in the same room -- there is no account,
no lobby and no server-side code registry to keep in sync. That makes the code
the only credential, so rooms are bounded (count, peers, message rate), an
address may only try a few codes (``_Guesses``), and
cross-origin WebSocket handshakes are refused: a web page on another site must
not be able to drive the relay on somebody else's behalf.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import os
import signal
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web

from league_cast_assist.telestrator.protocol import (
    API_VERSION,
    MAX_CONNECTIONS_PER_IP,
    MAX_MESSAGE_BYTES,
    MAX_MESSAGES_PER_SECOND,
    MAX_ROOMS_TRIED_PER_IP,
    MAX_STROKES,
    ROLES,
    ROOMS_TRIED_SECONDS,
    normalise_room,
    parse_state,
    valid_name,
    valid_password,
)
from league_cast_assist.telestrator.rooms import RoomRegistry

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
PAGES_DIR = Path(__file__).resolve().parent / "pages"
TICK_SECONDS = 0.03
SWEEP_TICKS = 33  # ~1 s: expire lingered layers
EVICT_TICKS = 2000  # ~60 s: drop empty rooms

LOGGER = logging.getLogger(__name__)

REGISTRY_KEY = web.AppKey("registry", RoomRegistry)
TICKER_KEY = web.AppKey("ticker", object)


class _RateLimiter:
    """One-second token window, enough to stop a stuck client busy-looping."""

    __slots__ = ("limit", "_window", "_count")

    def __init__(self, limit: int = MAX_MESSAGES_PER_SECOND) -> None:
        self.limit = limit
        self._window = 0.0
        self._count = 0

    def allow(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        if current - self._window >= 1.0:
            self._window = current
            self._count = 0
        self._count += 1
        return self._count <= self.limit


class _Guesses:
    """How many different codes and passwords an address has tried lately."""

    def __init__(
        self, limit: int = MAX_ROOMS_TRIED_PER_IP, seconds: float = ROOMS_TRIED_SECONDS
    ) -> None:
        self.limit = limit
        self.seconds = seconds
        self._tried: dict[str, dict[str, float]] = {}

    def allow(self, address: str, attempt: str, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        tried = {
            key: at
            for key, at in self._tried.get(address, {}).items()
            if current - at < self.seconds
        }
        self._tried[address] = tried
        if attempt not in tried and len(tried) >= self.limit:
            return False
        tried[attempt] = current
        return True

    def forget_old(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        self._tried = {
            address: tried
            for address, tried in self._tried.items()
            if any(current - at < self.seconds for at in tried.values())
        }


def _client_ip(request: web.Request) -> str:
    """Whom to count: the address Apache saw, which it adds at the end.

    What stands before it came from the caller. One household has a whole IPv6 /64.
    """
    forwarded = request.headers.get("X-Forwarded-For", "")
    address = forwarded.rsplit(",", 1)[-1].strip() if forwarded else request.remote or "unknown"
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address
    if parsed.version == 6 and parsed.ipv4_mapped is None:
        return str(ipaddress.ip_network((parsed, 64), strict=False))
    return address


def _origin_allowed(request: web.Request) -> bool:
    """Refuse a browser handshake from a site that is not serving the page.

    Non-browser clients (the desktop app, the CLI publisher) send no Origin and
    are allowed; every browser sends one, and it must match the host we were
    reached on -- including through Apache, which preserves Host.
    """
    origin = request.headers.get("Origin")
    if not origin:
        return True

    host = urlsplit(origin).netloc.casefold()
    return bool(host) and host == request.host.casefold()


def _rejection_detail(data: dict[str, Any]) -> str:
    strokes = data.get("strokes")
    if isinstance(strokes, list) and len(strokes) > MAX_STROKES:
        return f"too many strokes (limit {MAX_STROKES})"
    return "invalid drawing payload"


def create_app(pages_dir: Path | None = None) -> web.Application:
    pages = pages_dir or PAGES_DIR
    registry = RoomRegistry()
    connections_per_ip: dict[str, int] = {}
    guesses = _Guesses()

    async def health(_request: web.Request) -> web.Response:
        # Deliberately aggregate only: room codes and display names are the
        # credentials/identities of a private cast, so an unauthenticated probe
        # must not be able to enumerate them.
        return web.json_response(
            {
                "ok": True,
                "service": "telestrator",
                "api": API_VERSION,
                **registry.summary(),
            }
        )

    async def index(_request: web.Request) -> web.Response:
        raise web.HTTPFound("/overlay")

    def page(name: str) -> Any:
        async def handler(_request: web.Request) -> web.Response:
            return web.FileResponse(pages / name)

        return handler

    async def websocket(request: web.Request) -> web.WebSocketResponse:
        if not _origin_allowed(request):
            raise web.HTTPForbidden(text="Cross-origin connection refused")

        role = request.query.get("role", "viewer")
        if role not in ROLES:
            raise web.HTTPBadRequest(text="Invalid role")

        code = normalise_room(request.query.get("room", ""))
        if code is None:
            raise web.HTTPBadRequest(
                text="Room code must be 3-32 characters: letters, digits, - or _"
            )

        password = request.query.get("password", "")
        if not valid_password(password):
            raise web.HTTPBadRequest(text="Room password is too long")

        ip = _client_ip(request)
        if connections_per_ip.get(ip, 0) >= MAX_CONNECTIONS_PER_IP:
            raise web.HTTPTooManyRequests(text="Too many connections from this address")

        instance = request.query.get("instance", "")
        if len(instance) > 64:
            raise web.HTTPBadRequest(text="Invalid instance id")

        name = request.query.get("id", "").strip()
        if role != "viewer" and name and not valid_name(name):
            raise web.HTTPBadRequest(
                text="Display name must be 1-32 characters: letters, digits, - or _"
            )

        # Last, because it opens the room when nobody is there yet.
        if not guesses.allow(ip, f"{code}\n{password}"):
            raise web.HTTPTooManyRequests(
                text="Too many different room codes from this address; wait ten minutes"
            )

        room = registry.get(code, password)
        if room is None:
            raise web.HTTPServiceUnavailable(text="Too many open rooms; try again shortly")

        if not room.password_matches(password):
            raise web.HTTPForbidden(text="This room needs its password")

        if instance and instance in room.removed:
            raise web.HTTPForbidden(text="The producer removed you from this room")

        if role == "caster":
            # An empty display name is normal: the relay hands out caster1,
            # caster2, ... so nobody has to pick one before drawing.
            if not name:
                name = room.next_caster_name()
            if room.name_taken_by_other(name, instance):
                raise web.HTTPConflict(text="That display name is already in this room")
            if not room.can_add_caster(name):
                raise web.HTTPForbidden(text="Room is full")
        elif role == "control":
            requested, name = name, ""
            if not room.can_add_producer() and requested not in room.producers:
                raise web.HTTPForbidden(text="Too many producers in this room")
            if requested:
                # A second producer with the same name is numbered rather than
                # refused: two people helping produce is the normal case.
                name = (
                    room.next_producer_name(requested)
                    if room.producer_name_taken_by_other(requested, instance)
                    else requested
                )
            else:
                name = room.next_producer_name()
        elif len(room.listeners) >= room.max_listeners:
            raise web.HTTPForbidden(text="Too many viewers")

        socket = web.WebSocketResponse(heartbeat=20, max_msg_size=MAX_MESSAGE_BYTES)
        await socket.prepare(request)

        connections_per_ip[ip] = connections_per_ip.get(ip, 0) + 1

        try:
            if role == "caster":
                previous = room.casters.get(name)
                if previous is not None and not previous.closed:
                    # Same commentator reconnecting: replace the dead socket.
                    await previous.close(code=4001, message=b"Replaced by a newer connection")

                room.attach_caster(name, socket, instance)
                layer = room.get_layer(name)
                await socket.send_json(
                    {
                        "type": "hello",
                        "api": API_VERSION,
                        "room": room.code,
                        "caster": name,
                        "generation": layer["generation"],
                    }
                )
                await socket.send_str(room.history_payload())
                LOGGER.info("room %s: commentator connected: %s", room.code, name)
                await room.broadcast_presence()
                await room.broadcast()

            elif role == "control":
                previous = room.producers.get(name)
                if previous is not None and not previous.closed:
                    await previous.close(
                        code=4001, message=b"Replaced by a newer connection"
                    )

                room.attach_producer(name, socket, instance)
                await socket.send_json(
                    {
                        "type": "hello",
                        "api": API_VERSION,
                        "room": room.code,
                        "producer": name,
                        "features": ["match"],
                    }
                )
                # The producer page still needs the initial drawing snapshot;
                # history and presence follow so the message panel starts warm.
                await socket.send_str(room.payload())
                await socket.send_str(room.history_payload())
                match = room.match_payload()
                if match is not None:
                    await socket.send_str(match)
                LOGGER.info("room %s: producer connected: %s", room.code, name)
                await room.broadcast_presence()

            else:
                room.listeners.add(socket)
                await socket.send_str(room.payload())

            limiter = _RateLimiter()

            async for message in socket:
                if message.type != WSMsgType.TEXT:
                    continue

                if not limiter.allow():
                    LOGGER.warning("room %s: %s over message rate", room.code, role)
                    await socket.close(code=1008, message=b"Rate limit exceeded")
                    break

                try:
                    data = json.loads(message.data)
                except ValueError:
                    continue

                if not isinstance(data, dict):
                    continue

                if role == "control":
                    if data.get("type") == "chat":
                        error = await room.handle_chat(data, name, "control", socket)
                    elif data.get("type") == "match":
                        await room.handle_match(data, name)
                        continue
                    elif data.get("type") != "control":
                        continue
                    else:
                        error = await room.handle_control(data)
                    if error is not None:
                        await socket.send_json({"type": "error", "detail": error})

                elif role == "caster":
                    if data.get("type") == "chat":
                        error = await room.handle_chat(data, name, "caster", socket)
                        if error is not None:
                            await socket.send_json({"type": "error", "detail": error})
                        continue

                    if data.get("type") != "state":
                        continue

                    layer = room.get_layer(name)

                    if data.get("generation") != layer["generation"]:
                        await socket.send_json(
                            {"type": "clear", "generation": layer["generation"]}
                        )
                        continue

                    state = parse_state(data)
                    if state is None:
                        await socket.send_json(
                            {"type": "error", "detail": _rejection_detail(data)}
                        )
                        continue

                    layer.update(state)
                    room.touch()
                    room.request_broadcast()

        finally:
            connections_per_ip[ip] = max(0, connections_per_ip.get(ip, 1) - 1)

            if role == "caster":
                if room.detach_caster(name, socket):
                    LOGGER.info("room %s: commentator offline: %s", room.code, name)
                    await room.broadcast_presence()
                    await room.broadcast()
            elif role == "control":
                if room.detach_producer(name, socket):
                    LOGGER.info("room %s: producer offline: %s", room.code, name)
                    await room.broadcast_presence()
            else:
                room.listeners.discard(socket)
                room.touch()

        return socket

    async def _ticker(app: web.Application) -> None:
        tick = 0
        try:
            while True:
                await asyncio.sleep(TICK_SECONDS)
                tick += 1

                for room in registry.rooms_list():
                    await room.flush()

                if tick % SWEEP_TICKS == 0:
                    for room in registry.rooms_list():
                        if room.expire_layers():
                            await room.broadcast()
                        await room.tell_producers()

                if tick % EVICT_TICKS == 0:
                    registry.evict_idle()
                    guesses.forget_old()

        except asyncio.CancelledError:
            pass

    async def _start_ticker(app: web.Application) -> None:
        app[TICKER_KEY] = asyncio.create_task(_ticker(app))

    async def _stop_ticker(app: web.Application) -> None:
        task = app.get(TICKER_KEY)
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    app = web.Application()
    app[REGISTRY_KEY] = registry
    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    app.router.add_get("/overlay", page("overlay.html"))
    app.router.add_get("/control", page("control.html"))
    app.router.add_get("/ws", websocket)
    app.on_startup.append(_start_ticker)
    app.on_cleanup.append(_stop_ticker)
    return app


# ── embedded relay (used by the desktop app) ───────────────────────────────
class RelayServer:
    """Run the relay on a background thread -- used by the test suite.

    The shipped app does not host a relay: a loopback room would exclude every
    other commentator, so the app always connects to the hosted service.
    """

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
        self.host = host
        self.port = port
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._runner: web.AppRunner | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self, timeout: float = 5.0) -> None:
        if self.running:
            return

        self._ready.clear()
        self._error = None
        self._thread = threading.Thread(target=self._run, name="lca-telestrator", daemon=True)
        self._thread.start()

        if not self._ready.wait(timeout):
            raise RuntimeError("The telestrator relay did not start in time.")

        if self._error is not None:
            error = self._error
            self._thread = None
            raise RuntimeError(f"Could not start the telestrator relay: {error}") from error

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)

        try:
            runner = web.AppRunner(create_app(), access_log=None)
            loop.run_until_complete(runner.setup())
            site = web.TCPSite(runner, self.host, self.port)
            loop.run_until_complete(site.start())
            self._runner = runner
        except Exception as error:  # noqa: BLE001 - reported to the caller
            self._error = error
            self._ready.set()
            loop.close()
            return

        self._ready.set()
        try:
            loop.run_forever()
        finally:
            if self._runner is not None:
                loop.run_until_complete(self._runner.cleanup())
            loop.close()

    def stop(self, timeout: float = 5.0) -> None:
        loop = self._loop
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        self._thread = None
        self._loop = None
        self._runner = None


# ── standalone entry point (systemd) ───────────────────────────────────────
def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LeagueCastAssist telestrator relay.")
    parser.add_argument("--host", default=os.environ.get("LCA_TELESTRATOR_HOST", DEFAULT_HOST))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("LCA_TELESTRATOR_PORT", DEFAULT_PORT)),
    )
    parser.add_argument("--pages", default=os.environ.get("LCA_TELESTRATOR_PAGES", ""))
    args = parser.parse_args(argv)

    _configure_logging()
    LOGGER.info("open multi-room relay: any 3-32 character room code is accepted")

    app = create_app(Path(args.pages) if args.pages else None)
    # No access log: the addresses it would write hold room codes and passwords.
    web.run_app(
        app,
        host=args.host,
        port=args.port,
        print=lambda message: LOGGER.info(message),
        access_log=None,
    )
    return 0


def _handle_signal(_signum: int, _frame: Any) -> None:
    raise SystemExit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _handle_signal)
    raise SystemExit(main())
