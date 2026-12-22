"""The VoiceBots tab against a fake panel that answers as VoiceBotsTA's panel/server.js does."""

# ruff: noqa: F811

from __future__ import annotations

import copy
import json
import logging
import threading
from typing import Any

import httpx
import pytest
from PySide6.QtCore import QEventLoop, QTimer
from test_claims import CHANNEL, FakeClaimHub
from test_hub_client import (  # noqa: F401
    BUDA,
    HOME,
    LOUNGE,
    SERVICE,
    browser,
    hub,
    make_client,
    ring,
)

from league_cast_assist.hub.claims import ClaimSession
from league_cast_assist.hub.errors import BAD_RESPONSE, UNREACHABLE, HubError
from league_cast_assist.hub.voicebots import MAX_DELAY, MIN_DELAY, VoiceBotsClient
from league_cast_assist.ui.control_page import ControlPage
from league_cast_assist.ui.hub_session import HubSession
from league_cast_assist.ui.voicebots_page import VoiceBotsPage

ACCESS = "Bearer access-secret-2"
CLAIM = "Bearer claim-secret-1"

TEAM = {"id": "501", "name": "Team Blue"}
OUTPUT = {"id": "502", "name": "Casters"}


def relay(number: int, *, running: bool, muted: bool = True) -> dict[str, Any]:
    """One entry of ``GET /api/status``, as manager.js ``relayStatus()`` builds it."""
    report = {"starting": False, "muted": muted, "delayMs": 180000, "ready": True}
    return {
        "id": f"relay{number}",
        "label": f"Relay {number}",
        "short": str(number),
        "running": running,
        "failed": False,
        "stopReason": None,
        "stopRequested": None,
        "ports": {"link": 1, "control": 2, "captureStatus": 3, "monitor": 4},
        "guild": {"id": HOME["id"], "name": HOME["name"], "prefix": ""},
        "channels": {"team": TEAM, "endpoint": OUTPUT},
        "silenceTimeoutSeconds": 1800,
        "delaySeconds": 180,
        "agcSetting": True,
        "capture": {"active": running, "enabled": running, "failed": False, "agc": None},
        "player": {
            "active": running,
            "enabled": running,
            "failed": False,
            "controlUp": running,
            "report": report if running else None,
            "recentLog": [],
        },
    }


def listed(channel: dict[str, str], *, can_connect: bool = True) -> dict[str, Any]:
    return {
        **channel, "parentId": "9", "parentName": "Match 1", "position": 1, "members": 0,
        "canView": True, "canConnect": can_connect,
    }  # fmt: skip


class FakePanel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any, str]] = []
        self.relays = [relay(1, running=True), relay(2, running=False)]
        self.channels = [
            listed(TEAM), listed(OUTPUT), listed({"id": "503", "name": "Team Red"}),
            listed({"id": "504", "name": "Private"}, can_connect=False),
        ]  # fmt: skip
        self.answers: dict[str, tuple[int, Any]] = {}
        self.offline = False
        self.hold: dict[str, threading.Event] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body, request.headers["Authorization"]))
        assert not request.url.query
        relays, channels = copy.deepcopy(self.relays), copy.deepcopy(self.channels)
        if f"{request.method} {path}" in self.hold:
            self.hold[f"{request.method} {path}"].wait(5)
        if self.offline:
            raise httpx.ConnectError("down")
        if f"{request.method} {path}" in self.answers:
            status, answer = self.answers[f"{request.method} {path}"]
            return httpx.Response(status, json=answer)
        if request.method == "GET" and path == "/api/status":
            status = {
                "running": True, "relays": relays, "guild": HOME, "failed": False,
                "lastAction": None, "serverNow": 1, "claims": {},
                "delaySession": {"split": False, "clocks": None, "relayClocks": {}},
            }  # fmt: skip
            return httpx.Response(200, json={"ok": True, "status": status})
        if request.method == "GET" and path == "/api/channels":
            return httpx.Response(
                200, json={"ok": True, "channels": channels, "cached": True, "at": 1}
            )
        if path == "/api/channels":
            chosen = {"team": body["team"], "endpoint": body["endpoint"], "persisted": True}
            next(r for r in self.relays if r["id"] == body["relay"])["channels"] = chosen
            return httpx.Response(200, json={"ok": True, "channels": chosen, "delaySeconds": 180})
        return httpx.Response(200, json={"ok": True})

    def refuse(self, route: str, status: int, code: str, detail: str) -> None:
        self.answers[route] = (status, {"ok": False, "error": code, "detail": detail})

    def posts(self) -> list[tuple[str, Any, str]]:
        return [(path, body, auth) for method, path, body, auth in self.calls if method == "POST"]


@pytest.fixture
def panel() -> FakePanel:
    return FakePanel()


@pytest.fixture
def session(qapp, hub, ring) -> HubSession:  # noqa: ANN001
    # Signed in from the start, without a round trip through the browser.
    hub.servers = [HOME, LOUNGE]
    hub.issued = 1
    ring.entries[(SERVICE, BUDA)] = hub.refresh_token
    client = make_client(hub, ring, user_id=BUDA)
    client.resume()
    return HubSession(client)


@pytest.fixture
def claims() -> ClaimSession:
    return ClaimSession(FakeClaimHub(), start_thread=False)  # type: ignore[arg-type]


@pytest.fixture
def api(session, claims, panel) -> VoiceBotsClient:  # noqa: ANN001
    http = httpx.Client(transport=httpx.MockTransport(panel))
    return VoiceBotsClient(session.client, claims, http=http)


# ── the client ──────────────────────────────────────────────────────────────
ACTIONS = [
    ("start", ("relay1",), "/api/start", {"relay": "relay1"}),
    ("stop", ("relay1",), "/api/stop", {"relay": "relay1"}),
    ("start_all", (), "/api/start-all", {}),
    ("stop_all", (), "/api/stop-all", {}),
    ("mute", ("relay2",), "/api/mute", {"relay": "relay2"}),
    ("unmute", ("relay2",), "/api/unmute", {"relay": "relay2"}),
    ("reset", ("relay1",), "/api/reset", {"relay": "relay1"}),
    ("set_delay", (90,), "/api/delay", {"seconds": 90, "scope": "all"}),
    ("set_delay", (90, "relay2"), "/api/delay", {"seconds": 90, "relay": "relay2"}),
    ("sync_clocks", (700, 600), "/api/delay",
     {"liveSeconds": 700, "spectatorSeconds": 600, "scope": "all"}),
    ("clear_clocks", (), "/api/clocks/clear", {}),
    ("set_channels", ("relay2", TEAM, OUTPUT), "/api/channels",
     {"relay": "relay2", "team": TEAM, "endpoint": OUTPUT}),
    ("set_agc", ("relay1", False), "/api/agc", {"relay": "relay1", "enabled": False}),
]  # fmt: skip


@pytest.mark.parametrize(("method", "args", "path", "body"), ACTIONS)
def test_actions_send_the_claim_token(
    api, claims, panel, method, args, path, body  # noqa: ANN001
) -> None:
    claims.create(CHANNEL, ["voicebots"])
    getattr(api, method)(*args)
    assert panel.calls == [("POST", path, body, CLAIM)]


def test_reads_send_the_access_token(api, claims, panel) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    assert [r["id"] for r in api.status()["relays"]] == ["relay1", "relay2"]
    assert api.channels()[0]["name"] == "Team Blue"
    assert panel.calls == [
        ("GET", "/api/status", None, ACCESS), ("GET", "/api/channels", None, ACCESS),
    ]  # fmt: skip


def test_no_claim_sends_nothing(api, panel) -> None:  # noqa: ANN001
    with pytest.raises(HubError) as caught:
        api.mute("relay1")
    assert caught.value.code == "not_claimed"
    assert panel.calls == []


def test_a_renewed_claim_uses_the_newest_token(api, claims, panel) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    claims._next_at = 0
    claims.tick()
    api.mute("relay1")
    assert panel.posts()[0][2] == "Bearer claim-secret-2"


@pytest.mark.parametrize(
    ("answer", "code", "detail"),
    [
        ((409, {"ok": False, "error": "not_claimed", "detail": "Not in your claim."}),
         "not_claimed", "Not in your claim."),
        ((403, {"ok": False, "error": "not_permitted", "detail": "Needs a scope."}),
         "not_permitted", "Needs a scope."),
        ((502, "<html>"), BAD_RESPONSE,
         "The VoiceBots panel gave an unexpected answer (HTTP 502)."),
        ((200, {"ok": False}), BAD_RESPONSE,
         "The VoiceBots panel gave an unexpected answer (HTTP 200)."),
        # server.js start-all: 200, one relay refused.
        ((200, {"ok": False, "guild": "1", "results": [
            {"relay": "relay1", "result": {"ok": False, "error": "Relay 1 is already running"}},
            {"relay": "relay2", "result": {"ok": True}}]}),
         "service_busy", "relay1: Relay 1 is already running"),
        # server.js stop-all says ok even then.
        ((200, {"ok": True, "guild": "1", "results": [
            {"relay": "relay1", "result": {"ok": False, "error": "systemd refused"}}]}),
         "service_busy", "relay1: systemd refused"),
        # server.js delay with scope all.
        ((200, {"ok": False, "seconds": 90, "failed": [], "results": [
            {"relay": "relay1", "label": "Relay 1", "ok": True},
            {"relay": "relay2", "label": "Relay 2", "ok": False, "error": "timeout"}]}),
         "service_busy", "Relay 2: timeout"),
        ((200, {"ok": False, "error": "delay must be between 5 and 3600 seconds",
                "results": [], "failed": []}),
         "service_busy", "delay must be between 5 and 3600 seconds"),
    ],
)  # fmt: skip
def test_refusals(api, claims, panel, answer, code, detail) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    panel.answers["POST /api/start-all"] = answer
    with pytest.raises(HubError) as caught:
        api.start_all()
    assert (caught.value.code, caught.value.detail) == (code, detail)


def test_unreachable(api, panel) -> None:  # noqa: ANN001
    panel.offline = True
    with pytest.raises(HubError) as caught:
        api.status()
    assert caught.value.code == UNREACHABLE


# ── the page ────────────────────────────────────────────────────────────────
def wait_for(done) -> None:  # noqa: ANN001
    loop = QEventLoop()
    timer = QTimer()
    timer.timeout.connect(lambda: loop.quit() if done() else None)
    timer.start(10)
    QTimer.singleShot(5000, loop.quit)
    loop.exec()
    timer.stop()
    assert done()


def idle(page: VoiceBotsPage) -> None:
    wait_for(lambda: not page.workers)


@pytest.fixture
def page(session, claims, api):  # noqa: ANN001, ANN201
    page = VoiceBotsPage(session, claims, client=api)
    claims._on_change = page.render_all
    page.on_hub_changed()
    page.show()
    page._timer.stop()  # the tests say when to ask, so a slow machine adds no calls of its own
    idle(page)
    yield page
    page.shutdown()
    idle(page)
    page.hide()
    page.deleteLater()


def buttons(page: VoiceBotsPage) -> list:
    found = [page.start_all, page.stop_all, page.set_delay]
    for card in page.cards.values():
        found += [card.start, card.stop, card.mute, card.unmute, card.reset, card.team,
                  card.endpoint]  # fmt: skip
    return found


def test_status_shows_without_a_claim_but_nothing_can_be_pressed(page, panel) -> None:  # noqa: ANN001
    one, two = page.cards["relay1"], page.cards["relay2"]
    assert one.state.text() == "Running, delay 180 s"
    assert (one.sound.text(), one.sound.isVisible()) == ("MUTED", True)
    assert two.state.text() == "Stopped" and not two.sound.isVisible()
    assert one.team.currentText() == "Match 1 / Team Blue"
    assert one.endpoint.currentText() == "Match 1 / Casters"
    assert not any(b.isEnabled() for b in buttons(page))
    assert not page.delay.isEnabled() and page.hint.isVisible()

    panel.relays[0] = relay(1, running=True, muted=False)
    page.refresh()
    idle(page)
    assert one.sound.text() == "LIVE" and "#1d7a3a" in one.sound.styleSheet()
    assert panel.posts() == []


def test_a_new_relay_is_on_screen_at_once(page) -> None:  # noqa: ANN001
    page._on_status({"relays": [relay(3, running=True)]})
    page.render_all()
    assert page.cards["relay3"].sound.isVisible()


def test_the_claim_turns_the_buttons_on_and_its_end_off(page, claims) -> None:  # noqa: ANN001
    one, two = page.cards["relay1"], page.cards["relay2"]
    claims.create(CHANNEL, ["voicebots"])
    assert not page.hint.isVisible()
    assert [b.isEnabled() for b in (one.start, one.stop, one.mute, one.unmute, one.reset)] == [
        False, True, True, True, True]  # fmt: skip
    assert [b.isEnabled() for b in (two.start, two.stop, two.mute)] == [True, False, False]
    assert two.team.isEnabled() and not one.team.isEnabled()  # stopped relays only
    claims._end("forced")
    assert not any(b.isEnabled() for b in buttons(page))


def test_a_claim_on_something_else_is_not_enough(page, claims) -> None:  # noqa: ANN001
    claims.create(CHANNEL, [f"overlay:{CHANNEL}"])
    assert not any(b.isEnabled() for b in buttons(page))


def test_each_button_acts_on_its_own_relay(page, claims, panel) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    one, two = page.cards["relay1"], page.cards["relay2"]
    page.delay.setValue(95)
    pressed = [one.mute, one.unmute, one.reset, one.stop, two.start, page.start_all,
               page.stop_all, page.set_delay]  # fmt: skip
    for button in pressed:
        button.click()
        idle(page)
    assert [(p, b) for p, b, _ in panel.posts()] == [
        ("/api/mute", {"relay": "relay1"}), ("/api/unmute", {"relay": "relay1"}),
        ("/api/reset", {"relay": "relay1"}), ("/api/stop", {"relay": "relay1"}),
        ("/api/start", {"relay": "relay2"}), ("/api/start-all", {}), ("/api/stop-all", {}),
        ("/api/delay", {"seconds": 95, "scope": "all"}),
    ]  # fmt: skip
    assert {auth for _, _, auth in panel.posts()} == {CLAIM}


def test_picking_a_channel_saves_both(page, claims, panel) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    two = page.cards["relay2"]
    assert not two.team.model().item(3).isEnabled()  # the bot cannot join it
    two.team.setCurrentIndex(2)
    two.team.activated.emit(2)
    wait_for(lambda: "relay2" not in page._calls)  # before the next status is in
    red = {"id": "503", "name": "Team Red"}
    assert two.team.currentData() == red
    path, body, _ = panel.posts()[0]
    assert (path, body) == ("/api/channels", {"relay": "relay2", "team": red, "endpoint": OUTPUT})


def test_a_deleted_channel_is_still_named(page, panel) -> None:  # noqa: ANN001
    panel.relays[1]["channels"] = {"team": {"id": "77", "name": "Gone"}, "endpoint": OUTPUT}
    page.refresh()
    idle(page)
    assert page.cards["relay2"].team.currentText() == "Gone"


@pytest.mark.parametrize(
    ("status", "code"), [(409, "not_claimed"), (403, "not_permitted"), (409, "service_busy")]
)
def test_a_refusal_shows_its_detail_on_that_relay(page, claims, panel, status, code) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    panel.refuse("POST /api/mute", status, code, f"Refused with {code}.")
    one = page.cards["relay1"]
    one.mute.click()
    idle(page)
    assert (one.error.text(), one.error.isVisible()) == (f"Refused with {code}.", True)
    assert not page.cards["relay2"].error.isVisible()
    del panel.answers["POST /api/mute"]
    one.mute.click()
    idle(page)
    assert not one.error.isVisible()


@pytest.mark.parametrize(("live", "answer", "sent"), [
    (False, None, True), (True, True, True), (True, False, False),
])  # fmt: skip
def test_unmute_asks_only_during_a_live_game(page, claims, panel, live, answer, sent) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    asked: list[str] = []
    page.live_game = lambda: live
    page.confirm = lambda text: asked.append(text) or answer
    page.cards["relay1"].unmute.click()
    idle(page)
    assert asked == (["A game is live. Unmute Relay 1?"] if live else [])
    assert bool(panel.posts()) is sent
    page.cards["relay1"].mute.click()  # muting never asks
    assert len(asked) == int(live)
    idle(page)


def test_an_unreachable_panel_shows_no_old_mute_state(page, claims, panel) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    panel.offline = True
    page.refresh()
    idle(page)
    one = page.cards["relay1"]
    assert page.error.text() == "Could not reach the VoiceBots panel."
    assert one.state.text() == "Unknown" and not one.sound.isVisible()
    assert one.mute.isEnabled() and one.stop.isEnabled()
    panel.offline = False
    page.refresh()
    idle(page)
    assert not page.error.isVisible() and one.sound.isVisible()


def test_a_slow_start_does_not_block_the_other_relay(page, claims, panel) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    gate = panel.hold["POST /api/start"] = threading.Event()
    one, two = page.cards["relay1"], page.cards["relay2"]
    two.start.click()
    assert not two.start.isEnabled() and one.mute.isEnabled()
    one.mute.click()
    # Two threads, so either may arrive first.
    wait_for(lambda: {p for p, _, _ in panel.posts()} == {"/api/start", "/api/mute"})
    wait_for(lambda: "relay1" not in page._calls)
    assert "relay2" in page._calls  # still starting
    gate.set()
    idle(page)


def test_a_status_from_before_an_action_is_not_shown(page, claims, panel) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    panel.relays[0] = relay(1, running=True, muted=False)
    page.refresh()
    idle(page)
    shown: list[str] = []
    one = page.cards["relay1"]
    gate = panel.hold["GET /api/status"] = threading.Event()
    asked = len(panel.calls)
    page.refresh()  # answers "LIVE", but only after the mute
    wait_for(lambda: len(panel.calls) == asked + 1)
    del panel.hold["GET /api/status"]
    panel.relays[0] = relay(1, running=True, muted=True)
    one.mute.click()
    wait_for(lambda: "relay1" not in page._calls)
    page._on_status = lambda status, real=page._on_status: (
        shown.append(status["relays"][0]["player"]["report"]["muted"]), real(status))
    gate.set()
    idle(page)
    assert shown == [True] and one.sound.text() == "MUTED"


def test_it_asks_only_while_on_screen(page, panel) -> None:  # noqa: ANN001
    page.hide()
    page.show()
    assert page._timer.isActive() and page._timer.interval() == 2000
    idle(page)
    page.hide()
    assert not page._timer.isActive()
    before = len(panel.calls)
    gate = panel.hold["GET /api/status"] = threading.Event()
    page.show()
    assert page.cards["relay1"].state.text() == "Unknown"  # not the state from last time
    gate.set()
    idle(page)
    assert len(panel.calls) > before
    assert page.cards["relay1"].state.text().startswith("Running")


def test_nothing_starts_once_the_window_is_closing(page) -> None:  # noqa: ANN001
    page.shutdown()
    page.refresh()
    assert page.workers == [] and not page._timer.isActive()


def test_the_delay_field_keeps_what_is_being_typed(page, claims, panel) -> None:  # noqa: ANN001
    assert (page.delay.minimum(), page.delay.maximum(), page.delay.singleStep()) == (5, 3600, 1)
    assert (MIN_DELAY, MAX_DELAY) == (5, 3600)
    assert page.delay.value() == 180
    claims.create(CHANNEL, ["voicebots"])
    page.delay.setValue(60)
    page.refresh()
    idle(page)
    assert page.delay.value() == 60
    for entry in panel.relays:
        entry["delaySeconds"] = 61
    page.set_delay.click()
    idle(page)
    assert page.delay.value() == 61  # follows the panel again


def test_nothing_of_another_server_stays_on_screen(page, session, panel) -> None:  # noqa: ANN001
    gate = panel.hold["GET /api/status"] = threading.Event()
    page.refresh()  # an answer about the old server is on its way
    wait_for(lambda: len(panel.calls) == 3)
    del panel.hold["GET /api/status"]
    panel.relays = [dict(relay(1, running=False), id="test1", label="Test relay")]
    session.client.switch_server(LOUNGE["id"])
    page.on_hub_changed()
    assert page.cards == {} and page.channel_list is None
    gate.set()
    idle(page)
    assert list(page.cards) == ["test1"]
    page._server = None  # signed out
    page._forget()
    assert page.cards == {}


def test_no_token_is_logged(page, claims, panel, caplog) -> None:  # noqa: ANN001
    caplog.set_level(logging.DEBUG)
    claims.create(CHANNEL, ["voicebots"])
    panel.refuse("POST /api/mute", 409, "service_busy", "Busy.")
    page.cards["relay1"].mute.click()
    idle(page)
    panel.offline = True
    page.cards["relay1"].mute.click()
    idle(page)
    assert "Busy." in caplog.text and "secret" not in caplog.text


def test_the_control_tab_has_it_for_signed_in_users_only(qapp, hub, ring) -> None:  # noqa: ANN001
    client = make_client(hub, ring)
    session = HubSession(client)
    control = ControlPage(session, live_game=lambda: True)
    index = control.tabs.indexOf(control.voicebots_page)
    assert control.tabs.tabText(index) == "VoiceBots"
    assert not control.tabs.isTabVisible(index)
    client.sign_in(browser)
    session.changed.emit()
    assert control.tabs.isTabVisible(index)
    assert control.voicebots_page.live_game()
    control.voicebots_page.shutdown()
    assert control.voicebots_page.workers == []  # never shown, so it asked nothing
    client.sign_out()
    session.changed.emit()
    assert not control.tabs.isTabVisible(index)
    control.shutdown()
