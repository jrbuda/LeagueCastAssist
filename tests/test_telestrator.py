from __future__ import annotations

import asyncio
import json
import socket
import time

import aiohttp
import pytest

from league_cast_assist.telestrator import protocol
from league_cast_assist.telestrator.client import build_url
from league_cast_assist.telestrator.hub import TelestratorHub
from league_cast_assist.telestrator.rooms import RoomRegistry
from league_cast_assist.telestrator.server import RelayServer, _RateLimiter

RED = "#ff3333"


def stroke(points: list[float], width: float = 7, colour: str = RED) -> dict:
    return {"colour": colour, "width": width, "points": points}


# ── protocol ───────────────────────────────────────────────────────────────
def test_accepts_a_real_drawing() -> None:
    assert protocol.valid_strokes([stroke([0, 0, 10, 10, 20, 5]), stroke([1, 2])])


def test_rejects_too_many_strokes() -> None:
    assert not protocol.valid_strokes([stroke([0, 0])] * (protocol.MAX_STROKES + 1))


def test_rejects_odd_point_count() -> None:
    assert not protocol.valid_strokes([stroke([0, 0, 1])])


def test_rejects_non_finite_and_oversized_coordinates() -> None:
    assert not protocol.valid_strokes([stroke([0, float("inf")])])
    assert not protocol.valid_strokes([stroke([0, protocol.MAX_COORDINATE + 1])])


def test_rejects_bool_where_a_number_belongs() -> None:
    # bool is an int subclass; a JSON `true` must not become a coordinate.
    assert not protocol.valid_strokes([{"colour": RED, "width": True, "points": [0, 0]}])


def test_rejects_bad_colour_and_width() -> None:
    assert not protocol.valid_strokes([stroke([0, 0], colour="red")])
    assert not protocol.valid_strokes([stroke([0, 0], width=0)])
    assert not protocol.valid_strokes([stroke([0, 0], width=protocol.MAX_LINE_WIDTH + 1)])


def test_parse_state_requires_a_valid_canvas() -> None:
    good = {"width": 1920, "height": 1080, "strokes": [stroke([0, 0, 5, 5])]}
    assert protocol.parse_state(good) is not None

    for broken in (
        {**good, "width": 0},
        {**good, "height": protocol.MAX_CANVAS + 1},
        {**good, "width": True},
        {**good, "strokes": "nope"},
    ):
        assert protocol.parse_state(broken) is None


def test_chat_text_is_cleaned_and_bounded() -> None:
    assert protocol.normalise_chat_text("  hello\r\nthere  ") == "hello\nthere"
    assert protocol.normalise_chat_text("no\x00control\x07chars") == "nocontrolchars"
    assert protocol.normalise_chat_text("   ") is None
    assert protocol.normalise_chat_text("x" * (protocol.MAX_CHAT_LENGTH + 1)) is None
    assert protocol.normalise_chat_text(42) is None


def test_chat_targets_are_everyone_a_name_or_invalid() -> None:
    assert protocol.normalise_chat_target("") == ""
    assert protocol.normalise_chat_target(None) == ""
    assert protocol.normalise_chat_target("  alice ") == "alice"
    assert protocol.normalise_chat_target("not a name") is None
    assert protocol.normalise_chat_target(7) is None


def test_room_codes_are_normalised_for_humans() -> None:
    assert protocol.normalise_room("Friday-Night") == "friday-night"
    assert protocol.normalise_room("  FRIDAY-night  ") == "friday-night"
    assert protocol.normalise_room("cast_room_1") == "cast_room_1"
    # Only capitalisation is forgiven. Turning a space into a hyphen would drop
    # somebody into a room whose code they did not type.
    assert protocol.normalise_room("friday night") is None


def test_room_codes_reject_junk() -> None:
    for bad in ("", "ab", "x" * (protocol.MAX_ROOM_CODE + 1), "!!!", "fri day", None, 42):
        assert protocol.normalise_room(bad) is None


def test_build_url_keeps_existing_query() -> None:
    assert build_url("ws://h/ws?x=1", role="caster") == "ws://h/ws?x=1&role=caster"
    assert build_url("ws://h/ws", role="caster", room="") == "ws://h/ws?role=caster"
    assert (
        build_url("ws://h/ws", role="caster", room="r", password="p")
        == "ws://h/ws?role=caster&room=r&password=p"
    )


def test_publisher_starts_and_stops_cleanly() -> None:
    """A publisher pointed at nothing must still shut down without raising."""
    from league_cast_assist.telestrator.client import StrokePublisher

    publisher = StrokePublisher("caster1", f"ws://127.0.0.1:{_free_port()}/ws", room="qa")
    publisher.start()
    publisher.publish([stroke([0, 0, 10, 10])], 1920, 1080)
    publisher.stop()

    assert publisher.connected is False


def test_blank_room_link_keeps_the_name_the_relay_assigned() -> None:
    """A reconnect must not ask to be numbered again (producer -> producer2)."""
    from league_cast_assist.telestrator.client import ControlLink

    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()
    link = ControlLink(f"ws://127.0.0.1:{port}/ws", room="auto-chat")
    link.start()
    try:
        deadline = time.monotonic() + 5.0
        while not link.connected and time.monotonic() < deadline:
            time.sleep(0.02)
        assert link.connected is True
        assert link.assigned_name == "producer"
        assert "id=producer" in link.url
    finally:
        link.stop()
        relay.stop()


# ── hub ────────────────────────────────────────────────────────────────────
def test_clear_bumps_generation_and_drops_strokes() -> None:
    async def scenario() -> None:
        hub = TelestratorHub()
        layer = hub.get_layer("caster1")
        layer["strokes"] = [stroke([0, 0, 1, 1])]

        await hub.clear_layer("caster1")

        assert layer["strokes"] == []
        assert layer["generation"] == 1

    asyncio.run(scenario())


def test_snapshot_marks_connected_only_for_live_casters() -> None:
    hub = TelestratorHub(code="friday-night")
    hub.get_layer("caster1")

    snapshot = hub.snapshot()
    assert snapshot["room"] == "friday-night"
    assert snapshot["layers"]["caster1"]["connected"] is False


def test_layer_cap_is_enforced() -> None:
    hub = TelestratorHub(max_layers=2)
    hub.get_layer("a")
    hub.get_layer("b")

    assert hub.can_add_caster("a")
    assert not hub.can_add_caster("c")


def test_control_hides_a_layer() -> None:
    async def scenario() -> None:
        hub = TelestratorHub()
        hub.get_layer("caster1")

        error = await hub.handle_control(
            {"action": "set_visible", "caster": "caster1", "visible": False}
        )
        assert error is None
        assert hub.layers["caster1"]["visible"] is False

        assert await hub.handle_control({"action": "nonsense"})
        assert await hub.handle_control(
            {"action": "set_visible", "caster": "caster1", "visible": "no"}
        )
        assert hub.layers["caster1"]["visible"] is False

    asyncio.run(scenario())


def test_disconnect_lingers_then_expires() -> None:
    async def scenario() -> None:
        hub = TelestratorHub(linger_seconds=0.05)
        socket_stub = object()
        hub.attach_caster("caster1", socket_stub)
        hub.layers["caster1"]["strokes"] = [stroke([0, 0])]

        assert hub.detach_caster("caster1", socket_stub) is True
        # The drawing survives the first moment after the drop ...
        assert hub.layers["caster1"]["strokes"]
        assert hub.expire_layers() is False

        # ... and the whole row goes once the reconnect window has passed, so a
        # producer never keeps staring at their own "offline, 0 strokes" ghost.
        time.sleep(0.08)
        assert hub.expire_layers() is True
        assert "caster1" not in hub.layers
        assert "caster1" not in hub.instances

    asyncio.run(scenario())


def test_stale_socket_cannot_remove_the_new_owner() -> None:
    async def scenario() -> None:
        hub = TelestratorHub()
        old, new = object(), object()
        hub.attach_caster("caster1", new)
        hub.layers["caster1"]["strokes"] = [stroke([0, 0])]

        assert hub.detach_caster("caster1", old) is False
        assert hub.casters["caster1"] is new
        assert hub.layers["caster1"]["strokes"]

    asyncio.run(scenario())


def test_broadcast_is_coalesced() -> None:
    async def scenario() -> None:
        hub = TelestratorHub()
        hub.request_broadcast()
        hub.request_broadcast()
        hub.request_broadcast()

        assert hub._dirty is True
        await hub.flush()
        assert hub._dirty is False

    asyncio.run(scenario())


class _StubSocket:
    closed = False

    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_str(self, payload: str) -> None:
        self.frames.append(json.loads(payload))


def test_hub_routes_messages_and_keeps_only_room_history() -> None:
    async def scenario() -> None:
        hub = TelestratorHub()
        alice, bob, producer = _StubSocket(), _StubSocket(), _StubSocket()
        hub.attach_caster("alice", alice)
        hub.attach_caster("bob", bob)
        hub.attach_producer("producer", producer)

        assert await hub.handle_chat(
            {"text": "everyone ready?", "to": ""}, "producer", "control", producer
        ) is None
        assert await hub.handle_chat(
            {"text": "only for bob", "to": "bob"}, "producer", "control", producer
        ) is None

        room_frames = [frame for frame in alice.frames if frame.get("type") == "chat"]
        bob_frames = [frame for frame in bob.frames if frame.get("type") == "chat"]
        producer_frames = [
            frame for frame in producer.frames if frame.get("type") == "chat"
        ]

        assert [frame["text"] for frame in room_frames] == ["everyone ready?"]
        assert [frame["text"] for frame in bob_frames] == [
            "everyone ready?",
            "only for bob",
        ]
        assert [frame["text"] for frame in producer_frames] == [
            "everyone ready?",
            "only for bob",
        ]
        assert all(frame["role"] == "producer" for frame in producer_frames)
        assert [message["text"] for message in hub.messages] == ["everyone ready?"]

    asyncio.run(scenario())


def test_hub_rejects_a_direct_message_to_a_missing_peer() -> None:
    async def scenario() -> None:
        hub = TelestratorHub()
        producer = _StubSocket()
        hub.attach_producer("producer", producer)

        error = await hub.handle_chat(
            {"text": "hi", "to": "nobody"}, "producer", "control", producer
        )
        assert error == "nobody is not in the room"
        assert not [frame for frame in producer.frames if frame.get("type") == "chat"]

    asyncio.run(scenario())


def test_hub_presence_lists_casters_and_producers_not_viewers() -> None:
    hub = TelestratorHub()
    hub.attach_caster("alice", object())
    hub.attach_producer("producer", object())
    hub.listeners.add(object())

    assert hub.peer_list() == [
        {"name": "alice", "role": "caster"},
        {"name": "producer", "role": "producer"},
    ]
    assert hub.is_empty() is False


# ── registry ───────────────────────────────────────────────────────────────
def test_registry_keeps_rooms_apart() -> None:
    registry = RoomRegistry()
    first = registry.get("friday-night")
    second = registry.get("saturday-night")

    assert first is not second
    assert first.code == "friday-night"
    assert registry.get("friday-night") is first
    assert len(registry.rooms) == 2


def test_registry_evicts_only_idle_empty_rooms() -> None:
    registry = RoomRegistry(idle_seconds=0.0)
    empty = registry.get("empty-room")
    busy = registry.get("busy-room")
    busy.listeners.add(object())

    assert registry.evict_idle() == 1
    assert "empty-room" not in registry.rooms
    assert registry.get("busy-room") is not None
    assert empty is not None


def test_registry_refuses_when_full() -> None:
    registry = RoomRegistry(max_rooms=1, idle_seconds=10_000)
    assert registry.get("room-one") is not None
    assert registry.get("room-two") is None


# ── rate limiting ──────────────────────────────────────────────────────────
def test_rate_limiter_resets_each_second() -> None:
    limiter = _RateLimiter(limit=2)

    assert limiter.allow(now=100.0) is True
    assert limiter.allow(now=100.1) is True
    assert limiter.allow(now=100.2) is False
    assert limiter.allow(now=101.0) is True


# ── relay integration ──────────────────────────────────────────────────────
def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


ROOM = "cast-test"


def test_relay_at_end_to_end() -> None:
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()
    base = f"ws://127.0.0.1:{port}/ws"

    async def scenario() -> None:
        async with aiohttp.ClientSession() as session:
            caster = await session.ws_connect(f"{base}?role=caster&id=caster1&room={ROOM}")
            hello = await caster.receive_json(timeout=5)
            assert hello["type"] == "hello"
            assert hello["room"] == ROOM
            assert hello["api"] == protocol.API_VERSION

            viewer = await session.ws_connect(f"{base}?role=viewer&room={ROOM}")
            first = json.loads((await viewer.receive(timeout=5)).data)
            assert first["type"] == "snapshot"

            await caster.send_str(
                json.dumps(
                    {
                        "type": "state",
                        "generation": 0,
                        "width": 1920,
                        "height": 1080,
                        "strokes": [stroke([0, 0, 100, 100])],
                    }
                )
            )

            # State is coalesced on a 30 Hz ticker, so allow a moment for it.
            snapshot = await _receive_layers(viewer, min_strokes=1)
            assert len(snapshot["layers"]["caster1"]["strokes"]) == 1
            assert snapshot["layers"]["caster1"]["connected"] is True

            control = await session.ws_connect(f"{base}?role=control&room={ROOM}")
            await control.receive(timeout=5)  # initial snapshot
            await control.send_str(json.dumps({"type": "control", "action": "clear_all"}))

            clear = await _receive_type(caster, "clear")
            assert clear == {"type": "clear", "generation": 1}

            cleared = await _receive_layers(viewer, min_strokes=0)
            assert cleared["layers"]["caster1"]["strokes"] == []

            await control.close()
            await viewer.close()
            await caster.close()

    try:
        asyncio.run(scenario())
    finally:
        relay.stop()


async def _receive_layers(socket: aiohttp.ClientWebSocketResponse, min_strokes: int) -> dict:
    deadline = asyncio.get_running_loop().time() + 5.0
    last: dict = {}
    while asyncio.get_running_loop().time() < deadline:
        message = await socket.receive(timeout=5)
        if message.type != aiohttp.WSMsgType.TEXT:
            continue
        data = json.loads(message.data)
        if data.get("type") != "snapshot":
            continue
        last = data
        strokes = data["layers"].get("caster1", {}).get("strokes", [])
        if len(strokes) >= min_strokes:
            return data
    return last


async def _receive_type(
    socket: aiohttp.ClientWebSocketResponse, kind: str
) -> dict:
    """Skip presence/history frames and return the first frame of ``kind``."""
    deadline = asyncio.get_running_loop().time() + 5.0
    while asyncio.get_running_loop().time() < deadline:
        message = await socket.receive(timeout=5)
        if message.type != aiohttp.WSMsgType.TEXT:
            continue
        data = json.loads(message.data)
        if data.get("type") == kind:
            return data
    raise AssertionError(f"never received a {kind!r} frame")


def test_rooms_are_isolated() -> None:
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()
    base = f"ws://127.0.0.1:{port}/ws"

    async def scenario() -> None:
        async with aiohttp.ClientSession() as session:
            other_viewer = await session.ws_connect(f"{base}?role=viewer&room=room-b")
            first = json.loads((await other_viewer.receive(timeout=5)).data)
            assert "caster1" not in first["layers"]

            caster = await session.ws_connect(f"{base}?role=caster&id=caster1&room=room-a")
            await caster.receive_json(timeout=5)

            await caster.send_str(
                json.dumps(
                    {
                        "type": "state",
                        "generation": 0,
                        "width": 1920,
                        "height": 1080,
                        "strokes": [stroke([0, 0])],
                    }
                )
            )

            # room-b is quiet: no cross-room broadcast reaches its viewer.
            with pytest.raises(TimeoutError):
                await other_viewer.receive(timeout=0.4)

            await caster.close()
            await other_viewer.close()

    try:
        asyncio.run(scenario())
    finally:
        relay.stop()


def test_relay_rejects_bad_and_missing_room_codes() -> None:
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()

    async def scenario() -> None:
        async with aiohttp.ClientSession() as session:
            for query in ("role=viewer", "role=viewer&room=ab", "role=viewer&room=!!!"):
                with pytest.raises(aiohttp.WSServerHandshakeError) as error:
                    await session.ws_connect(f"ws://127.0.0.1:{port}/ws?{query}")
                assert error.value.status == 400

    try:
        asyncio.run(scenario())
    finally:
        relay.stop()


def test_health_reports_rooms() -> None:
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()

    async def scenario() -> dict:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{port}/health") as response:
                assert response.status == 200
                return await response.json()

    try:
        payload = asyncio.run(scenario())
    finally:
        relay.stop()

    assert payload["ok"] is True
    assert payload["service"] == "telestrator"
    assert payload["rooms"] == 0


def test_password_protects_a_room() -> None:
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()
    base = f"ws://127.0.0.1:{port}/ws"

    async def scenario() -> None:
        async with aiohttp.ClientSession() as session:
            # The first connection creates the room and sets its password.
            owner = await session.ws_connect(
                f"{base}?role=control&room=locked-room&password=hunter2"
            )
            await owner.receive(timeout=5)

            for query in (
                "role=viewer&room=locked-room",
                "role=viewer&room=locked-room&password=wrong",
            ):
                with pytest.raises(aiohttp.WSServerHandshakeError) as error:
                    await session.ws_connect(f"{base}?{query}")
                assert error.value.status == 403

            guest = await session.ws_connect(
                f"{base}?role=viewer&room=locked-room&password=hunter2"
            )
            await guest.receive(timeout=5)

            await guest.close()
            await owner.close()

    try:
        asyncio.run(scenario())
    finally:
        relay.stop()


def test_blank_display_name_gets_a_numbered_one() -> None:
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()
    base = f"ws://127.0.0.1:{port}/ws"

    async def scenario() -> None:
        async with aiohttp.ClientSession() as session:
            first = await session.ws_connect(f"{base}?role=caster&room=auto-names")
            hello = await first.receive_json(timeout=5)
            assert hello["caster"] == "caster1"

            second = await session.ws_connect(f"{base}?role=caster&room=auto-names")
            hello = await second.receive_json(timeout=5)
            assert hello["caster"] == "caster2"

            await second.close()
            await first.close()

    try:
        asyncio.run(scenario())
    finally:
        relay.stop()


def test_duplicate_display_name_is_refused_not_stolen() -> None:
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()
    base = f"ws://127.0.0.1:{port}/ws"

    async def scenario() -> None:
        async with aiohttp.ClientSession() as session:
            first = await session.ws_connect(
                f"{base}?role=caster&id=alice&instance=one&room=names"
            )
            await first.receive_json(timeout=5)

            with pytest.raises(aiohttp.WSServerHandshakeError) as error:
                await session.ws_connect(
                    f"{base}?role=caster&id=alice&instance=two&room=names"
                )
            assert error.value.status == 409

            # The original commentator keeps drawing.
            await first.send_str(
                json.dumps(
                    {
                        "type": "state",
                        "generation": 0,
                        "width": 1920,
                        "height": 1080,
                        "strokes": [stroke([0, 0])],
                    }
                )
            )
            await first.close()

    try:
        asyncio.run(scenario())
    finally:
        relay.stop()


def test_health_does_not_leak_room_codes() -> None:
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()

    async def scenario() -> str:
        async with aiohttp.ClientSession() as session:
            room = await session.ws_connect(
                f"ws://127.0.0.1:{port}/ws?role=viewer&room=secret-room-code"
            )
            await room.receive(timeout=5)
            async with session.get(f"http://127.0.0.1:{port}/health") as response:
                body = await response.text()
            await room.close()
            return body

    try:
        body = asyncio.run(scenario())
    finally:
        relay.stop()

    assert "secret-room-code" not in body
    assert '"rooms": 1' in body


def test_producer_can_remove_a_caster_immediately() -> None:
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()
    base = f"ws://127.0.0.1:{port}/ws"

    async def scenario() -> None:
        async with aiohttp.ClientSession() as session:
            caster = await session.ws_connect(f"{base}?role=caster&id=alice&room=remove-test")
            await caster.receive_json(timeout=5)
            viewer = await session.ws_connect(f"{base}?role=viewer&room=remove-test")
            await viewer.receive(timeout=5)

            control = await session.ws_connect(f"{base}?role=control&room=remove-test")
            await control.receive(timeout=5)
            await control.send_str(
                json.dumps({"type": "control", "action": "remove", "caster": "alice"})
            )

            snapshot = json.loads((await viewer.receive(timeout=5)).data)
            assert "alice" not in snapshot["layers"]

            await control.close()
            await viewer.close()
            await caster.close()

    try:
        asyncio.run(scenario())
    finally:
        relay.stop()


async def _collect_frames(
    socket: aiohttp.ClientWebSocketResponse, seconds: float = 0.6
) -> list[dict]:
    """Read text frames for a short window, ignoring socket close frames."""
    frames: list[dict] = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return frames
        try:
            message = await socket.receive(timeout=remaining)
        except TimeoutError:
            return frames
        if message.type != aiohttp.WSMsgType.TEXT:
            continue
        try:
            data = json.loads(message.data)
        except ValueError:
            continue
        if isinstance(data, dict):
            frames.append(data)


def test_room_messages_reach_peers_and_replay_on_join() -> None:
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()
    base = f"ws://127.0.0.1:{port}/ws"

    async def scenario() -> None:
        async with aiohttp.ClientSession() as session:
            caster = await session.ws_connect(
                f"{base}?role=caster&id=alice&room=chat-room"
            )
            await caster.receive_json(timeout=5)  # hello

            control = await session.ws_connect(
                f"{base}?role=control&id=producer&room=chat-room"
            )
            await _collect_frames(control, 0.4)  # hello, snapshot, history, presence
            await _collect_frames(caster, 0.2)

            await control.send_str(
                json.dumps({"type": "chat", "text": "two minutes to draft", "to": ""})
            )

            caster_frames = await _collect_frames(caster)
            control_frames = await _collect_frames(control)
            caster_chat = [
                frame for frame in caster_frames if frame.get("type") == "chat"
            ]
            control_chat = [
                frame for frame in control_frames if frame.get("type") == "chat"
            ]
            assert [frame["text"] for frame in caster_chat] == [
                "two minutes to draft"
            ]
            assert [frame["text"] for frame in control_chat] == [
                "two minutes to draft"
            ]
            assert caster_chat[0]["sender"] == "producer"
            assert caster_chat[0]["role"] == "producer"

            late = await session.ws_connect(
                f"{base}?role=control&id=producer2&room=chat-room"
            )
            late_frames = await _collect_frames(late, 0.6)
            history = [
                frame for frame in late_frames if frame.get("type") == "chat_history"
            ]
            assert history
            assert [message["text"] for message in history[0]["messages"]] == [
                "two minutes to draft"
            ]

            await late.close()
            await control.close()
            await caster.close()

    try:
        asyncio.run(scenario())
    finally:
        relay.stop()


def test_direct_message_reaches_only_the_named_peer() -> None:
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()
    base = f"ws://127.0.0.1:{port}/ws"

    async def scenario() -> None:
        async with aiohttp.ClientSession() as session:
            alice = await session.ws_connect(
                f"{base}?role=caster&id=alice&room=dm-room"
            )
            bob = await session.ws_connect(f"{base}?role=caster&id=bob&room=dm-room")
            control = await session.ws_connect(
                f"{base}?role=control&id=producer&room=dm-room"
            )
            await _collect_frames(control, 0.4)
            await _collect_frames(alice, 0.3)
            await _collect_frames(bob, 0.3)

            await control.send_str(
                json.dumps(
                    {"type": "chat", "text": "check your audio", "to": "alice"}
                )
            )

            alice_frames = await _collect_frames(alice)
            bob_frames = await _collect_frames(bob)
            control_frames = await _collect_frames(control)

            assert [
                frame["text"]
                for frame in alice_frames
                if frame.get("type") == "chat"
            ] == ["check your audio"]
            assert not [
                frame for frame in bob_frames if frame.get("type") == "chat"
            ]
            assert [
                frame["text"]
                for frame in control_frames
                if frame.get("type") == "chat"
            ] == ["check your audio"]

            # A direct note is not part of the replay history.
            late = await session.ws_connect(
                f"{base}?role=control&id=producer2&room=dm-room"
            )
            late_frames = await _collect_frames(late, 0.5)
            history = [
                frame for frame in late_frames if frame.get("type") == "chat_history"
            ]
            assert history
            assert history[0]["messages"] == []

            await late.close()
            await control.close()
            await bob.close()
            await alice.close()

    try:
        asyncio.run(scenario())
    finally:
        relay.stop()


def test_caster_and_producer_may_share_a_display_name() -> None:
    """The page's room link and the drawing publisher are the same person.

    They connect separately, so a shared name must not look like an impostor
    and lock the commentator out of drawing.
    """
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()
    base = f"ws://127.0.0.1:{port}/ws"

    async def scenario() -> None:
        async with aiohttp.ClientSession() as session:
            control = await session.ws_connect(
                f"{base}?role=control&id=alice&instance=chat&room=named-room"
            )
            await control.receive_json(timeout=5)

            caster = await session.ws_connect(
                f"{base}?role=caster&id=alice&instance=draw&room=named-room"
            )
            hello = await caster.receive_json(timeout=5)
            assert hello["caster"] == "alice"

            await caster.close()
            await control.close()

    try:
        asyncio.run(scenario())
    finally:
        relay.stop()


def test_blank_producer_names_are_numbered_not_refused() -> None:
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()
    base = f"ws://127.0.0.1:{port}/ws"

    async def scenario() -> None:
        async with aiohttp.ClientSession() as session:
            first = await session.ws_connect(f"{base}?role=control&room=prod-names")
            first_hello = await first.receive_json(timeout=5)
            second = await session.ws_connect(f"{base}?role=control&room=prod-names")
            second_hello = await second.receive_json(timeout=5)

            assert first_hello["producer"] == "producer"
            assert second_hello["producer"] == "producer2"

            await second.close()
            await first.close()

    try:
        asyncio.run(scenario())
    finally:
        relay.stop()


def test_control_page_offers_room_messages() -> None:
    port = _free_port()
    relay = RelayServer(port=port)
    relay.start()

    async def scenario() -> str:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{port}/control") as response:
                assert response.status == 200
                return await response.text()

    try:
        body = asyncio.run(scenario())
    finally:
        relay.stop()

    assert "Room messages" in body
    assert "sendMessage" in body
