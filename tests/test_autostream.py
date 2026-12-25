"""The AutoStream tab against a fake portal that answers as LeagueStream's portal does."""

# ruff: noqa: F811

from __future__ import annotations

import copy
import json
import logging
import threading
from typing import Any

import httpx
import pytest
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
from test_voicebots import wait_for

from league_cast_assist.hub.claims import ClaimSession
from league_cast_assist.hub.errors import BAD_RESPONSE, UNREACHABLE, HubError
from league_cast_assist.hub.leaguestream import LeagueStreamClient
from league_cast_assist.ui.autostream_page import AutoStreamPage
from league_cast_assist.ui.control_page import ControlPage
from league_cast_assist.ui.hub_session import HubSession

ACCESS = "Bearer access-secret-2"
CLAIM = "Bearer claim-secret-1"
AUTOSTREAM = f"autostream:{CHANNEL}"
CODE = "NA04a1b-7f3c-11ef"
SCENES = ["Starting", "Draft", "Waiting", "Game", "Break", "Ending", "Technical", "Interview"]
TEAMS = {
    "best_of": 5,
    "blue": {"name": "Foxes", "logo": "red_foxes", "score": 1},
    "red": {"name": "Owls", "logo": None, "score": 2},
}


class LeagueStreamClaimHub(FakeClaimHub):
    def request(self, *args: Any, **kwargs: Any) -> Any:
        answer = super().request(*args, **kwargs)
        tokens = answer.get("claim_tokens")
        if tokens:
            tokens["leaguestream"] = tokens.pop("voicebots")
        return answer


def node(name: str, **changes: Any) -> dict[str, Any]:
    """One entry of the orchestrator's ``public_node()``."""
    return {
        "id": 1, "name": name, "role": "pov", "enabled": True, "stale": False,
        "phase": "InProgress", "publish": {"streaming": True, "key": None},
        "publish_paths": [f"pov/{name}"], "game": {"running": True}, **changes,
    }  # fmt: skip


def running(channel: str = CHANNEL, **changes: Any) -> dict[str, Any]:
    """One entry of the orchestrator's ``SoloStreamer.summary()``."""
    return {
        "active": True, "id": f"solo-{channel}", "state": "live", "step": "live", "code": CODE,
        "channel": channel, "node": "node1", "map": 1, "maps": 3,
        "scene": {"current": "Game", "by_hand": False, "scenes": SCENES,
                  "logos": ["red_foxes", "night_owls"]},
        "teams": None, "last_error": None, **changes,
    }  # fmt: skip


class FakePortal:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any, str]] = []
        self.nodes = [
            node("node1"), node("node2", stale=True), node("node3", game={"running": False}),
            node("spare", enabled=False),
        ]  # fmt: skip
        self.solo: list[dict[str, Any]] = []
        self.paths = [{"name": "pov/node1", "online": True}, {"name": "old", "online": False}]
        self.answers: dict[str, tuple[int, Any]] = {}
        self.offline = False
        self.hold: dict[str, threading.Event] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "lca.budaslounge.com" and not request.url.query
        path = request.url.path.removeprefix("/producer/api")
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body, request.headers["Authorization"]))
        solo = copy.deepcopy(self.solo)
        if path in self.hold:
            self.hold[path].wait(5)
        if self.offline:
            raise httpx.ConnectError("down")
        if path in self.answers:
            status, answer = self.answers[path]
            return httpx.Response(status, json=answer)
        answers = {
            "/state": {"nodes": self.nodes, "solo": solo,
                       "restream": {"error": None, "paths": self.paths}},
            "/nodes": {"nodes": self.nodes},
            "/restream": {"error": None, "paths": self.paths},
            "/solo": {"ok": True, "sessions": [
                {"channel": s["channel"], "stream": {"live": s["active"], "restarts": 0}}
                for s in solo]},
        }  # fmt: skip
        return httpx.Response(200, json=answers.get(path, {"ok": True}))

    def refuse(self, path: str, status: int, code: str, detail: str) -> None:
        self.answers[path] = (status, {"ok": False, "error": code, "detail": detail})

    def posts(self) -> list[tuple[str, Any]]:
        return [(path, body) for method, path, body, _ in self.calls if method == "POST"]


@pytest.fixture
def portal() -> FakePortal:
    return FakePortal()


@pytest.fixture
def session(qapp, hub, ring) -> HubSession:  # noqa: ANN001
    hub.servers = [HOME, LOUNGE]
    hub.issued = 1
    ring.entries[(SERVICE, BUDA)] = hub.refresh_token
    client = make_client(hub, ring, user_id=BUDA)
    client.resume()
    return HubSession(client)


def permit(session: HubSession, *scopes: str) -> None:
    from dataclasses import replace

    session.client.user = replace(session.client.user, scopes=scopes)


@pytest.fixture
def claims() -> ClaimSession:
    return ClaimSession(LeagueStreamClaimHub(), start_thread=False)  # type: ignore[arg-type]


@pytest.fixture
def api(session, claims, portal) -> LeagueStreamClient:  # noqa: ANN001
    http = httpx.Client(transport=httpx.MockTransport(portal))
    return LeagueStreamClient(session.client, claims, http=http)


# ── the client ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("name", ["state", "nodes", "restream", "solo"])
def test_reads_send_the_access_token(api, claims, portal, name) -> None:  # noqa: ANN001
    claims.create(CHANNEL, [AUTOSTREAM])
    assert getattr(api, name)()
    assert portal.calls == [("GET", f"/{name}", None, ACCESS)]


@pytest.mark.parametrize("action", ["solo_start", "solo_stop", "solo_scene", "solo_teams"])
def test_controls_send_the_newest_claim_token(api, claims, portal, action) -> None:  # noqa: ANN001
    claims.create(CHANNEL, [AUTOSTREAM])
    api.control(action, {"channel": CHANNEL})
    claims._next_at = 0
    claims.tick()
    api.control(action, {"channel": CHANNEL})
    call = ("POST", f"/control/{action}", {"channel": CHANNEL})
    assert portal.calls == [(*call, CLAIM), (*call, "Bearer claim-secret-2")]


def test_no_claim_sends_nothing(api, portal) -> None:  # noqa: ANN001
    with pytest.raises(HubError) as caught:
        api.control("solo_stop", {})
    assert caught.value.code == "not_claimed" and portal.calls == []


@pytest.mark.parametrize("answer", [(418, "<html>"), (200, {"nodes": None}), (500, {"ok": False})])
def test_an_answer_that_is_not_the_portals(api, portal, answer) -> None:  # noqa: ANN001
    portal.answers["/state"] = answer
    with pytest.raises(HubError) as caught:
        api.state()
    assert caught.value.code == BAD_RESPONSE
    portal.offline = True
    with pytest.raises(HubError) as caught:
        api.state()
    assert caught.value.code == UNREACHABLE


# ── the page ────────────────────────────────────────────────────────────────
def idle(page: AutoStreamPage) -> None:
    wait_for(lambda: not page.workers)


def refresh(page: AutoStreamPage) -> None:
    page.refresh()
    idle(page)


@pytest.fixture
def page(session, claims, api):  # noqa: ANN001, ANN201
    permit(session, "leaguestream:view", "leaguestream:solo")
    page = AutoStreamPage(session, claims, client=api)
    page.confirm_live = lambda _channel: True
    claims._on_change = page.render_all
    page.on_hub_changed()
    page.show()
    page._timer.stop()  # the tests say when to ask
    idle(page)
    yield page
    page.shutdown()
    idle(page)
    page.hide()
    page.deleteLater()


@pytest.fixture
def live(page, claims, portal):  # noqa: ANN001, ANN201
    """The page while an autostream runs on the claimed channel."""
    claims.create(CHANNEL, [AUTOSTREAM, "pov-node:node1"])
    portal.solo = [running()]
    refresh(page)
    return page


def test_the_status_shows_nodes_streams_and_paths(page, portal) -> None:  # noqa: ANN001
    assert page.streams.text() == "None"
    assert page.nodes.text().splitlines() == [
        "node1: online, in game, sending its picture",
        "node2: offline",
        "node3: online, not in a game, not sending",
    ]
    assert page.paths.text().splitlines() == ["pov/node1: receiving", "old: nothing arriving"]
    portal.solo = [
        running(),
        running("bigbuda", active=False, state="failed", last_error="no lobby"),
    ]
    refresh(page)
    assert page.streams.text().splitlines() == [
        f"{CHANNEL}: LIVE on Twitch. Game 1 of 3. Scene: Game.",
        f"Node: node1, tournament code {CODE}",
        "bigbuda: failed",
        f"Node: node1, tournament code {CODE}",
        "Last error: no lobby",
    ]
    assert {auth for *_, auth in portal.calls} == {ACCESS}


def test_start_needs_the_autostream_and_a_node(page, claims) -> None:  # noqa: ANN001
    assert not page.start.isEnabled() and page.hint.isVisible()
    claims.create(CHANNEL, [AUTOSTREAM])
    assert not page.start.isEnabled()
    claims.change(["pov-node:node1", "pov-node:node3"], [])
    assert page.start.isEnabled() and not page.hint.isVisible()
    assert [page.node.itemText(i) for i in range(page.node.count())] == ["node1", "node3"]
    assert page.channel.text() == CHANNEL
    page.node.setCurrentIndex(1)
    claims.change([], ["pov-node:node1"])
    assert page.node.currentText() == "node3"
    claims.change([], [AUTOSTREAM])  # a node alone is not enough
    assert not page.start.isEnabled()
    claims._end("forced")
    assert not page.start.isEnabled() and page.node.count() == 0


def test_start_sends_the_form(page, claims, portal) -> None:  # noqa: ANN001
    claims.create(CHANNEL, [AUTOSTREAM, "pov-node:node1"])
    assert (page.maps.minimum(), page.maps.maximum(), page.maps.value()) == (1, 9, 1)
    assert page.title.maxLength() == 140
    page.code.setText(f"  {CODE} ")
    page.start.click()
    idle(page)
    page.maps.setValue(3)
    page.title.setText(" Finals ")
    page.start.click()
    idle(page)
    body = {"channel": CHANNEL, "code": CODE, "node": "node1", "maps": 1}
    assert portal.posts() == [
        ("/control/solo_start", body),
        ("/control/solo_start", {**body, "maps": 3, "title": "Finals"}),
    ]


@pytest.mark.parametrize("code", ["", "NA04a", "x" * 65, "NA04 a1b7f", "NA04_a1b7f"])
def test_a_wrong_code_is_not_sent(page, claims, portal, code) -> None:  # noqa: ANN001
    claims.create(CHANNEL, [AUTOSTREAM, "pov-node:node1"])
    page.code.setText(code)
    page.start.click()
    assert "6 to 64 characters" in page.error.text() and page.error.isVisible()
    assert portal.posts() == [] and page.workers == []


def test_while_it_runs_there_are_scenes_and_no_start(live, portal) -> None:  # noqa: ANN001
    assert not live.start_box.isVisible() and live.control_box.isVisible()
    assert [b.text() for b in live.scenes.values()] == ["Auto", *SCENES]
    marked = [n for n, b in live.scenes.items() if b.styleSheet()]
    assert marked == ["auto", "Game"]
    live.scenes["Break"].click()
    idle(live)
    live.scenes["auto"].click()
    idle(live)
    assert portal.posts() == [
        ("/control/solo_scene", {"channel": CHANNEL, "scene": "Break"}),
        ("/control/solo_scene", {"channel": CHANNEL, "scene": "auto"}),
    ]
    portal.solo[0]["scene"].update(current="Break", by_hand=True)
    refresh(live)
    assert [n for n, b in live.scenes.items() if b.styleSheet()] == ["Break"]
    assert "Scene: Break (chosen by hand)" in live.streams.text()


def test_another_channels_autostream_cannot_be_steered(page, claims, portal) -> None:  # noqa: ANN001
    claims.create(CHANNEL, [AUTOSTREAM, "pov-node:node1"])
    portal.solo = [running("bigbuda")]
    refresh(page)
    assert page.start.isEnabled() and not page.control_box.isVisible()
    assert not page.teams.isVisible() and page.scenes == {}


def test_nothing_can_be_pressed_once_the_claim_ends(live, claims) -> None:  # noqa: ANN001
    assert live.stop.isEnabled() and live.teams.send.isEnabled()
    claims._end("forced")
    assert not live.stop.isEnabled() and not live.teams.send.isEnabled()
    assert not any(b.isEnabled() for b in live.scenes.values())
    assert CHANNEL in live.streams.text()  # still running, and still shown


@pytest.mark.parametrize("answer", [True, False])
def test_stop_asks_first(live, portal, answer) -> None:  # noqa: ANN001
    asked: list[str] = []
    live.confirm = lambda text: asked.append(text) or answer
    live.stop.click()
    idle(live)
    assert asked == [f"Stop the autostream on {CHANNEL}? Its Twitch stream ends."]
    assert portal.posts() == ([("/control/solo_stop", {"channel": CHANNEL})] if answer else [])


def test_teams_are_filled_in_swapped_and_sent(live, portal) -> None:  # noqa: ANN001
    portal.solo[0]["teams"] = TEAMS
    refresh(live)
    assert live.teams.value() == TEAMS
    assert live.teams.logos["blue"].currentText() == "red foxes"
    live.teams.swap.click()
    assert portal.posts() == []  # only the form
    live.teams.scores["blue"].setValue(3)
    refresh(live)  # must not undo it
    live.teams.send.click()
    idle(live)
    sent = {"best_of": 5, "blue": {**TEAMS["red"], "score": 3}, "red": TEAMS["blue"]}
    assert portal.posts() == [("/control/solo_teams", {"channel": CHANNEL, **sent})]
    assert live.teams.value() == TEAMS  # follows the stream again


def test_what_is_typed_while_teams_are_sent_stays(live, portal) -> None:  # noqa: ANN001
    gate = portal.hold["/control/solo_teams"] = threading.Event()
    live.teams.names["blue"].setText("Foxes")
    live.teams.send.click()
    live.teams.names["red"].setText("Owls")
    gate.set()
    idle(live)
    assert live.teams.names["red"].text() == "Owls"
    portal.solo = [running(id="solo-next")]  # another autostream starts afresh
    refresh(live)
    assert live.teams.names["red"].text() == ""


ERRORS = [
    (400, "invalid_request"), (401, "token_missing"), (401, "token_invalid"),
    (403, "not_permitted"), (403, "claim_required"), (403, "gate_refused"), (404, "not_found"),
    (409, "claimed_by_other"), (409, "already_claimed_by_you"), (409, "not_claimed"),
    (409, "service_busy"), (410, "claim_ended"), (429, "rate_limited"),
    (501, "not_implemented"), (502, "upstream_failed"), (503, "hub_unavailable"),
]  # fmt: skip


@pytest.mark.parametrize(("status", "code"), ERRORS)
def test_every_refusal_shows_its_detail(live, portal, status, code) -> None:  # noqa: ANN001
    portal.refuse("/control/solo_scene", status, code, f"Because of {code}.")
    live.scenes["Break"].click()
    idle(live)
    busy = "AutoStream is busy: " if code == "service_busy" else ""
    assert live.error.text() == f"{busy}Because of {code}." and live.error.isVisible()
    del portal.answers["/control/solo_scene"]
    live.scenes["Break"].click()
    idle(live)
    assert not live.error.isVisible()


def test_without_the_permission_there_is_only_the_status(live, session) -> None:  # noqa: ANN001
    permit(session, "leaguestream:view")
    live.on_hub_changed()
    assert "AutoStream permission" in live.hint.text() and live.hint.isVisible()
    boxes = (live.start_box, live.control_box, live.teams)
    assert not any(box.isVisible() for box in boxes)
    assert CHANNEL in live.streams.text()


def test_an_unreachable_portal_leaves_only_stop(live, portal) -> None:  # noqa: ANN001
    portal.offline = True
    refresh(live)
    assert live.error.text() == "Could not reach LeagueStream."
    assert live.streams.text() == live.nodes.text() == "Unknown"
    assert live.stop.isEnabled() and not live.start.isEnabled()


def test_a_status_from_before_an_action_is_not_shown(live, portal) -> None:  # noqa: ANN001
    gate = portal.hold["/state"] = threading.Event()
    asked = len(portal.calls)
    live.refresh()  # answers with "Game", but only after the change
    wait_for(lambda: len(portal.calls) == asked + 1)
    del portal.hold["/state"]
    shown: list[str] = []
    live._on_status = lambda reply, real=live._on_status: (
        shown.append(reply[0]["solo"][0]["scene"]["current"]), real(reply))
    portal.solo[0]["scene"].update(current="Break", by_hand=True)
    live.scenes["Break"].click()
    wait_for(lambda: "action" not in live._calls)
    gate.set()
    idle(live)
    assert shown == ["Break"]


def test_it_asks_only_while_on_screen(page, portal) -> None:  # noqa: ANN001
    page.hide()
    page.show()
    assert page._timer.isActive() and page._timer.interval() == 5000
    assert page.nodes.text() == "Unknown"  # not the state from last time
    idle(page)
    page.hide()
    assert not page._timer.isActive()
    page.shutdown()
    before = len(portal.calls)
    page.refresh()
    assert page.workers == [] and len(portal.calls) == before


def test_no_token_is_logged(live, portal, caplog) -> None:  # noqa: ANN001
    caplog.set_level(logging.DEBUG)
    portal.refuse("/control/solo_scene", 409, "service_busy", "Busy.")
    live.scenes["Break"].click()
    idle(live)
    portal.offline = True
    live.scenes["Break"].click()
    idle(live)
    assert "Busy." in caplog.text and "secret" not in caplog.text


def test_the_control_tab_has_it_for_signed_in_users_only(qapp, hub, ring) -> None:  # noqa: ANN001
    client = make_client(hub, ring)
    session = HubSession(client)
    control = ControlPage(session)
    index = control.tabs.indexOf(control.autostream_page)
    assert control.tabs.tabText(index) == "AutoStream"
    assert not control.tabs.isTabVisible(index)
    client.sign_in(browser)
    session.changed.emit()
    assert control.tabs.isTabVisible(index)
    assert control.autostream_page.workers == []  # never shown, so it asked nothing
    control.autostream_page.shutdown()
    control.shutdown()


def test_going_live_is_asked_first(page, claims, portal) -> None:  # noqa: ANN001
    claims.create(CHANNEL, [AUTOSTREAM, "pov-node:node1"])
    page.code.setText(CODE)
    asked = []
    page.confirm_live = lambda channel: asked.append(channel) or False
    page.start.click()
    assert asked == [CHANNEL] and portal.posts() == [] and page.workers == []


@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_stream_server_that_is_off_is_said_in_plain_words(status) -> None:  # noqa: ANN001
    """Cloudflare answers with a page of its own, not with ours."""
    http = httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(status, text="<html>"))
    )
    with pytest.raises(HubError) as caught:
        LeagueStreamClient(None, None, http=http)._send("GET", "/api/state", "token", 5)  # type: ignore[arg-type]
    assert str(caught.value) == "The stream server is off or still starting."
    assert caught.value.status == status
