"""What the review of 2026-12-24 found in the shared drawing."""

from __future__ import annotations

import asyncio
import socket
import time

import aiohttp
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

from league_cast_assist.config import AppSettings
from league_cast_assist.telestrator.client import ControlLink
from league_cast_assist.telestrator.hub import TelestratorHub
from league_cast_assist.telestrator.server import RelayServer, _Guesses
from league_cast_assist.ui.comms import CommsPanel
from league_cast_assist.ui.room_chat import RoomChat
from league_cast_assist.ui.telestrator_page import TelestratorPage

STROKE = {"colour": "#ff0000", "width": 7, "points": [1, 2, 3, 4]}


@pytest.fixture
def relay():  # noqa: ANN201
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = RelayServer(port=port)
    server.start()
    yield f"ws://127.0.0.1:{port}/ws"
    server.stop()


async def _until(peer, kind: str, check=lambda data: True) -> dict:  # noqa: ANN001
    while True:
        data = await peer.receive_json(timeout=5)
        if data.get("type") == kind and check(data):
            return data


def test_an_address_may_only_try_a_few_codes() -> None:
    guesses = _Guesses(limit=3, seconds=60)
    assert all(guesses.allow("a", code, now=0) for code in ("one", "two", "three"))
    assert not guesses.allow("a", "four", now=1)
    assert guesses.allow("a", "one", now=1)  # OBS tries its own room again and again
    assert guesses.allow("b", "four", now=1)
    assert guesses.allow("a", "four", now=62)
    guesses.forget_old(now=500)
    assert guesses._tried == {}


def test_guessing_neither_finds_nor_fills_rooms(relay) -> None:  # noqa: ANN001
    async def scenario() -> list[int]:
        found = []
        async with aiohttp.ClientSession() as session:
            for i in range(14):
                try:
                    # The first address is what a caller can make up.
                    async with session.ws_connect(
                        f"{relay}?role=viewer&room=ember-{i:03d}",
                        headers={"X-Forwarded-For": f"10.0.0.{i}, 203.0.113.9"},
                    ):
                        found.append(101)
                except aiohttp.WSServerHandshakeError as error:
                    found.append(error.status)
        return found

    assert asyncio.run(scenario()) == [101] * 10 + [429] * 4


def test_a_stuck_viewer_does_not_hold_up_the_others() -> None:
    class Viewer:
        def __init__(self, stuck: bool) -> None:
            self.stuck, self.got = stuck, []

        async def send_str(self, message: str) -> None:
            if self.stuck:
                await asyncio.sleep(3600)
            self.got.append(message)

    async def scenario() -> tuple[float, int]:
        room = TelestratorHub("room")
        good = Viewer(False)
        room.listeners = {Viewer(True), good}
        start = time.monotonic()
        for _ in range(5):
            await room.broadcast()
        return time.monotonic() - start, len(good.got)

    took, got = asyncio.run(scenario())
    assert took < 1 and got == 5


def test_a_slow_viewer_gets_the_newest_picture_in_the_end() -> None:
    class Slow:
        got: list[str] = []

        async def send_str(self, message: str) -> None:
            await asyncio.sleep(0.05)
            self.got.append(message)

    async def scenario() -> None:
        room = TelestratorHub("room")
        room.listeners = {Slow()}
        for strokes in range(4):
            room.get_layer("ana")["strokes"] = [STROKE] * strokes
            await room.broadcast()
        await asyncio.sleep(0.3)
        assert Slow.got[-1] == room.payload() and len(Slow.got) == 2

    asyncio.run(scenario())


def test_the_producer_sees_casters_come_draw_and_go(relay) -> None:  # noqa: ANN001
    async def scenario() -> None:
        async with aiohttp.ClientSession() as session:
            producer = await session.ws_connect(
                f"{relay}?role=control&person=producer1&room=cast-one"
            )
            caster = await session.ws_connect(
                f"{relay}?role=caster&person=anasperson&id=ana&instance=x1&room=cast-one"
            )
            hello = await _until(caster, "hello")
            await _until(producer, "snapshot", lambda d: "ana" in d["layers"])
            await caster.send_json(
                {"type": "state", "width": 1920, "height": 1080, "strokes": [STROKE],
                 "generation": hello["generation"]}
            )
            await _until(producer, "snapshot", lambda d: d["layers"]["ana"]["strokes"])
            await producer.send_json(
                {"type": "control", "action": "set_visible", "caster": "ana", "visible": False}
            )
            await _until(producer, "snapshot", lambda d: not d["layers"]["ana"]["visible"])

            await producer.send_json({"type": "control", "action": "remove", "caster": "ana"})
            await _until(producer, "snapshot", lambda d: d["layers"] == {})
            while not caster.closed:
                await caster.receive(timeout=5)
            with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
                await session.ws_connect(
                    f"{relay}?role=caster&person=anasperson&id=ana&instance=x1&room=cast-one"
                )
            assert refused.value.status == 403
            await producer.close()

    asyncio.run(scenario())


def _wait_for(check, qapp, seconds: float = 5) -> None:  # noqa: ANN001
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end
        qapp.processEvents()
        time.sleep(0.01)


def test_a_wrong_password_can_be_corrected(relay, qapp) -> None:  # noqa: ANN001
    host = ControlLink(relay, room="cast-one", password="right")
    host.start()
    _wait_for(lambda: host.connected, qapp)
    settings = AppSettings()
    settings.telestrator.relay_url = relay
    settings.telestrator.room_code = "cast-one"
    settings.telestrator.room_password = "wrong"
    page = TelestratorPage(settings)
    try:
        page._join()
        assert not page._password_edit.isEnabled()
        _wait_for(page._join_button.isEnabled, qapp)
        assert "wrong password" in page._status_label.text()
        page._password_edit.setText("right")
        page._on_password_changed()
        page._join()
        _wait_for(lambda: "Connected" in page._status_label.text(), qapp)
    finally:
        page.shutdown()
        page.deleteLater()
        host.stop()
        qapp.processEvents()


def test_drawing_can_start_again_after_the_window_closed(qapp) -> None:  # noqa: ANN001
    class Overlay:
        closes = 0

        def close(self) -> None:
            self.closes += 1

    class Publisher:
        assigned_name = "ana"
        stopped = False

        def stop(self) -> None:
            self.stopped = True

    page = TelestratorPage(AppSettings())
    overlay, publisher = Overlay(), Publisher()
    page._overlay, page._publisher = overlay, publisher
    page._on_overlay_closed()
    assert page._overlay is None and page._publisher is None and publisher.stopped
    assert "Start drawing" in page._status_label.text()
    page._on_overlay_closed()
    assert overlay.closes == 1
    page.shutdown()
    page.deleteLater()
    qapp.processEvents()


def test_what_others_type_is_never_markup(qapp) -> None:  # noqa: ANN001
    evil = '<img src="//example.invalid/s/x.png">'
    chat = RoomChat()
    panel = CommsPanel(chat)
    chat.add({"id": "1", "sender": evil, "text": evil, "to": evil, "at": 1})
    shown = [label for label in panel.findChildren(QLabel) if "example.invalid" in label.text()]
    assert len(shown) == 3
    assert all(label.textFormat() == Qt.TextFormat.PlainText for label in shown)
    panel.deleteLater()
    qapp.processEvents()
