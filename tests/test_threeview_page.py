"""The Three-lane view tab against a fake portal that plays the whole flow."""

# ruff: noqa: F811

from __future__ import annotations

import copy
import json
import time
from typing import Any

import httpx
import pytest
from PySide6.QtCore import QEvent
from PySide6.QtGui import QFocusEvent, QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel
from test_autostream import (  # noqa: F401
    CLAIM,
    FakePortal,
    api,
    claims,
    idle,
    permit,
    session,
)
from test_claims import CHANNEL
from test_hub_client import browser, hub, make_client, ring  # noqa: F401

from league_cast_assist.config import AppSettings
from league_cast_assist.hub.clock_sync import clock_report
from league_cast_assist.models import MatchState, PlayerState
from league_cast_assist.ui.control_page import ControlPage
from league_cast_assist.ui.hub_session import HubSession
from league_cast_assist.ui.threeview_page import ThreeViewPage, riot_ids

PYKE = "Pyke Wazowski#LEGGO"
NODES = ["node1", "node2", "node3"]
HELD = ["threeview", *(f"pov-node:{node}" for node in NODES)]
ROLES = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
ROSTER = [
    {"player": f"{side} {role}#NA1", "team": side, "role": role, "champion": "Ornn"}
    for side in ("blue", "red") for role in ROLES
]  # fmt: skip
BLUE, RED = ([f"{side} {role}#NA1" for role in ("TOP", "MIDDLE", "BOTTOM")]
             for side in ("blue", "red"))  # fmt: skip


class ViewPortal(FakePortal):
    """Answers as the orchestrator's ThreeView does."""

    def __init__(self) -> None:
        super().__init__()
        self.friends: dict[str, list[str]] = {node: [] for node in NODES}
        self.session: dict[str, Any] = {}
        self.view: dict[str, Any] | None = None
        self.fail: set[str] = set()
        self.roster: list[dict[str, Any]] | None = ROSTER

    def state(self) -> dict[str, Any]:
        nodes = [{"node": n, **s} for n, s in self.session.items()]
        done = any(s["phase"] == "attached" for s in self.session.values())
        return copy.deepcopy({
            "active": bool(nodes), "match_id": 77 if done else None, "names": [], "nodes": nodes,
            "roster": self.roster if done else None, "view": self.view,
        })  # fmt: skip

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/producer/api")
        answer = super().__call__(request)
        if path in self.answers:
            return answer
        body = json.loads(request.content) if request.content else {}
        if path.endswith("/friends"):
            names = self.friends[path.split("/")[2]]
            return httpx.Response(200, json={"friends": [{"name": n} for n in names]})
        if path == "/control/nodes_attach":
            for node in body["nodes"]:
                bad = node in self.fail
                self.session[node] = {
                    "phase": "failed" if bad else "attached", "friend": None if bad else PYKE,
                    "error": "Vanguard does not start" if bad else None,
                }  # fmt: skip
        elif path == "/control/nodes_detach":
            self.session, self.view = {}, None
        elif path == "/control/view_start":
            self.view = {"running": True, "clock": "ok", "side": body["side"], "lanes": [
                {"lane": i, "node": node, "player": body["players"][str(i)], "offset": 0.2,
                 "sync": "synced", "behind": None, "receiving": True, "error": None}
                for i, node in enumerate(NODES, 1)]}  # fmt: skip
        elif path == "/control/view_players":
            self.view["side"] = body["side"]
            for lane in self.view["lanes"]:
                lane["player"] = body["players"][str(lane["lane"])]
        elif path == "/control/view_stop":
            self.view = None
        elif path not in ("/threeview", "/control/view_sync"):
            return answer
        return httpx.Response(200, json=self.state())

    def controls(self) -> list[tuple[str, Any]]:
        return [(p.removeprefix("/control/"), b) for p, b in self.posts()]


def game(match_id: int | None = 77, **changes: Any) -> MatchState:
    state = MatchState(
        source="liveclient", match_id=match_id, game_time_seconds=600.0,
        game_time_polled_at=time.monotonic(),
    ).model_copy(update=changes)  # fmt: skip
    state.blue_team.players = [
        PlayerState(stable_key=n, riot_id=n) for n in (PYKE, "Top Lane#NA1", "NoTag")
    ]
    return state


@pytest.fixture
def portal() -> ViewPortal:
    return ViewPortal()


@pytest.fixture
def settings() -> AppSettings:
    return AppSettings()


@pytest.fixture
def make(session, claims, api, settings):  # noqa: ANN001, ANN201
    pages = []

    def build() -> ThreeViewPage:
        page = ThreeViewPage(session, claims, client=api, settings=lambda: settings)
        claims._on_change = page.render_all
        page.on_hub_changed()
        page.show()
        for timer in page._timers:
            timer.stop()  # the tests say when to ask
        page._clock_timer.setInterval(10**6)
        idle(page)
        pages.append(page)
        return page

    permit(session, "leaguestream:view", "leaguestream:pov")
    yield build
    for page in pages:
        page.shutdown()
        idle(page)
        page.hide()
        page.deleteLater()


@pytest.fixture
def page(make, claims):  # noqa: ANN001, ANN201
    claims.create(CHANNEL, HELD)
    return make()


def look(page: ThreeViewPage) -> None:
    page.refresh()
    page.refresh_friends()
    idle(page)


@pytest.fixture
def attached(page, portal):  # noqa: ANN001, ANN201
    portal.friends = {node: [PYKE] for node in NODES}
    page.players.setPlainText(PYKE)
    look(page)
    page.attach.click()
    idle(page)
    return page


@pytest.fixture
def running(attached, portal):  # noqa: ANN001, ANN201
    attached.start.click()
    idle(attached)
    portal.calls.clear()
    return attached


def pick(combo, value: str) -> None:  # noqa: ANN001
    combo.setCurrentIndex(combo.findData(value))
    combo.activated.emit(combo.currentIndex())


# ── the list and the friends ────────────────────────────────────────────────
@pytest.mark.parametrize(("text", "names", "ok"), [
    (f" {PYKE} \n\n{PYKE}\nA B C#1234", [PYKE, "A B C#1234"], True),
    ("", [], False), ("NoTag", ["NoTag"], False), ("Two#Tags#Here", ["Two#Tags#Here"], False),
    ("\n".join(f"Player{i}#NA1" for i in range(11)), None, False),
])  # fmt: skip
def test_riot_ids(text, names, ok) -> None:  # noqa: ANN001
    found, wrong = riot_ids(text)
    assert (wrong == "") is ok and (names is None or found == names)


def test_the_list_comes_from_the_game_and_is_remembered(page, make, settings) -> None:  # noqa: ANN001
    assert not page.fill.isEnabled() and not page.friends_box.isEnabled()
    page.on_match_state(game())
    page.fill.click()
    assert page.players.toPlainText().splitlines() == [PYKE, "Top Lane#NA1"]
    assert settings.threeview.players == [PYKE, "Top Lane#NA1"]
    assert make().players.toPlainText().splitlines() == [PYKE, "Top Lane#NA1"]
    page.on_match_state(game(source="debug"))
    assert not page.fill.isEnabled()


def test_a_partly_failed_friend_request(page, portal) -> None:  # noqa: ANN001
    portal.friends["node2"] = [PYKE.upper()]
    portal.refuse("/nodes/node3/friends", 502, "upstream_failed", "no answer")
    portal.answers["/control/friends_request"] = (
        200, {"results": [{"name": "Top#NA1", "ok": True},
                          {"name": PYKE, "ok": False, "error": "player not found"}]},
    )  # fmt: skip
    page.players.setPlainText(f"Top#NA1\n{PYKE}")
    look(page)
    assert page.cells[("node2", PYKE)].text() == "accepted"
    assert page.cells[("node1", PYKE)].text() == "not a friend"
    assert page.cells[("node3", PYKE)].text() == "starting, or League does not answer"
    page.send.click()
    idle(page)
    sent = {b["node"]: b["names"] for _a, b in portal.controls()}
    assert sent == {"node1": ["Top#NA1", PYKE], "node2": ["Top#NA1"], "node3": ["Top#NA1", PYKE]}
    assert {c[3] for c in portal.calls if c[0] == "POST"} == {CLAIM}
    assert page.cells[("node1", "Top#NA1")].text() == "sent"
    assert page.cells[("node1", PYKE)].text() == "player not found"
    portal.friends["node1"] = ["top#na1"]
    look(page)
    assert page.cells[("node1", "Top#NA1")].text() == "accepted"


def test_a_wrong_name_locks_the_next_steps(page, portal) -> None:  # noqa: ANN001
    page.players.setPlainText("NoTag")
    assert "NoTag" in page.wrong.text() and not page.friends_box.isEnabled()
    assert not page.attach.isEnabled()


# ── after claiming ──────────────────────────────────────────────────────────
@pytest.mark.parametrize(("names", "accepted", "step"), [
    ("", [], "players_box"),
    (PYKE, ["node1", "node2"], "friends_box"),
    (PYKE, NODES, "attach_box"),
])  # fmt: skip
def test_a_new_claim_leads_to_the_first_open_step(page, portal, names, accepted, step) -> None:  # noqa: ANN001
    page.resize(500, 300)
    portal.friends.update({node: [PYKE] for node in accepted})
    page.players.setPlainText(names)
    page._friends = {}
    page.lead_to_next_step()
    look(page)
    QTest.qWait(100)
    bar = page._scroll.verticalScrollBar()
    assert bar.value() == min(getattr(page, step).y(), bar.maximum())
    assert (bar.value() > 100) is (step != "players_box")
    bar.setValue(0)
    look(page)  # only once: the next look leaves the page where it is
    QTest.qWait(100)
    assert bar.value() == 0


# ── the nodes ───────────────────────────────────────────────────────────────
def test_attach_waits_for_a_friend_on_every_node(page, portal) -> None:  # noqa: ANN001
    page.players.setPlainText(PYKE)
    portal.friends.update(node1=[PYKE], node2=["Somebody Else#NA1"])
    look(page)
    assert not page.attach.isEnabled()
    assert "node2 and node3" in page.attach_hint.text() and "node1" not in page.attach_hint.text()
    portal.friends.update(node2=[PYKE], node3=[PYKE.lower()])
    look(page)
    assert page.attach.isEnabled()
    page.attach.click()
    idle(page)
    assert portal.controls() == [("nodes_attach", {"nodes": NODES, "names": [PYKE]})]
    assert page.node_labels["node1"].text() == f"node1: in the game, through {PYKE}"
    assert not page.attach.isEnabled() and page.detach.isEnabled()


def test_one_missed_answer_does_not_lock_the_join_button(page, portal) -> None:  # noqa: ANN001
    portal.friends = {node: [PYKE] for node in NODES}
    page.players.setPlainText(PYKE)
    look(page)
    portal.refuse("/nodes/node1/friends", 502, "upstream_failed", "no answer")
    look(page)
    assert page.cells[("node1", PYKE)].text() == "accepted" and page.attach.isEnabled()
    look(page)  # twice in a row: it really does not answer
    assert page.cells[("node1", PYKE)].text() == "starting, or League does not answer"
    assert not page.attach.isEnabled()
    del portal.answers["/nodes/node1/friends"]
    look(page)
    assert page.attach.isEnabled()


def test_a_failed_node_is_tried_again_alone(page, portal) -> None:  # noqa: ANN001
    portal.fail = {"node2"}
    portal.friends = {node: [PYKE] for node in NODES}
    page.players.setPlainText(PYKE)
    look(page)
    page.attach.click()
    idle(page)
    assert "Vanguard does not start" in page.node_labels["node2"].text()
    assert not page.retry["node2"].isHidden() and page.retry["node1"].isHidden()
    assert not page.lanes_box.isEnabled() and not page.start.isEnabled()
    portal.fail = set()
    page.retry["node2"].click()
    idle(page)
    assert portal.controls()[-1] == ("nodes_attach", {"nodes": ["node2"], "names": [PYKE]})
    assert page.retry["node2"].isHidden() and page.start.isEnabled()


def test_detach_asks_first(running, portal) -> None:  # noqa: ANN001
    asked: list[str] = []
    running.confirm = lambda text: asked.append(text) or False
    running.detach.click()
    idle(running)
    assert portal.controls() == [] and "OBS" in asked[0]
    running.confirm = lambda _text: True
    running.detach.click()
    idle(running)
    assert portal.controls() == [("nodes_detach", {})]
    assert running.node_labels == {} and not running.stop.isEnabled()


# ── the lanes and the view ──────────────────────────────────────────────────
def test_the_view_starts_with_blue_top_mid_and_adc(attached, portal) -> None:  # noqa: ANN001
    assert [p.currentData() for p in attached.pickers] == BLUE
    assert attached.pickers[0].currentText() == "Blue Top: blue TOP#NA1 (Ornn)"
    attached.on_match_state(game())
    portal.calls.clear()
    attached.start.click()
    idle(attached)
    (first, clock), (second, body) = portal.controls()
    assert (first, second) == ("clock", "view_start")  # the clock of now goes first
    assert clock["match_id"] == 77 and clock["game_time"] == 600.0 and clock["age_ms"] < 5000
    assert body == {"side": "blue", "players": dict(zip("123", BLUE, strict=True))}
    assert "node1: in time (+0.2 s)" in attached.view_status.text()
    attached.confirm = lambda _text: False
    attached.stop.click()
    assert portal.controls()[-1][0] == "view_start"
    attached.confirm = lambda _text: True
    attached.stop.click()
    idle(attached)
    assert portal.controls()[-1] == ("view_stop", {}) and attached.start.isEnabled()


def test_a_choice_before_the_start_is_only_sent_with_it(attached, portal) -> None:  # noqa: ANN001
    portal.calls.clear()
    pick(attached.side, "red")
    pick(attached.pickers[1], BLUE[1])
    look(attached)
    assert portal.controls() == []
    attached.start.click()
    idle(attached)
    players = {"1": RED[0], "2": BLUE[1], "3": RED[2]}
    assert portal.controls() == [("view_start", {"side": "red", "players": players})]


def test_changes_apply_at_once_while_it_runs(running, portal) -> None:  # noqa: ANN001
    pick(running.pickers[2], "blue UTILITY#NA1")
    idle(running)
    players = {"1": BLUE[0], "2": BLUE[1], "3": "blue UTILITY#NA1"}
    assert portal.controls() == [("view_players", {"side": "blue", "players": players})]
    pick(running.side, "red")
    idle(running)
    assert portal.controls()[-1][1] == {
        "side": "red", "players": dict(zip("123", RED, strict=True))
    }  # fmt: skip
    assert [p.currentData() for p in running.pickers] == RED


def test_a_side_without_known_roles_has_to_be_chosen(running, portal) -> None:  # noqa: ANN001
    portal.roster = [{**p, "role": None} if p["team"] == "red" else p for p in ROSTER]
    look(running)
    pick(running.side, "red")
    look(running)  # the running view does not undo a choice that is half made
    assert portal.controls() == [] and [p.currentIndex() for p in running.pickers] == [-1] * 3
    for picker, name in zip(running.pickers, RED, strict=True):
        pick(picker, name)
    idle(running)
    assert portal.controls() == [
        ("view_players", {"side": "red", "players": dict(zip("123", RED, strict=True))})
    ]


def test_a_refused_change_shows_what_really_runs(running, portal) -> None:  # noqa: ANN001
    portal.refuse("/control/view_players", 409, "service_busy", "Not now.")
    pick(running.side, "red")
    idle(running)
    idle(running)
    assert "Not now." in running.error.text()
    assert [p.currentData() for p in running.pickers] == BLUE


@pytest.mark.parametrize(("view", "lane", "hint"), [
    ({}, {}, ""),
    ({}, {"sync": "off", "offset": 2.5}, ""),
    ({}, {"sync": "off", "offset": -4.0}, "Out of sync, press Sync now"),
    ({}, {"sync": "behind", "offset": -7.4, "behind": 7.4},
     "The nodes are 7.4 s behind you. Hold your own view back by 7.4 s to match."),
    ({"clock": "wrong_game"}, {"sync": "wrong_game", "offset": None},
     "The nodes are in a different match. Open the same match on this PC, or press Leave "
        "and join again."),
    ({"clock": "no_clock"}, {"sync": "no_clock", "offset": None},
     "LCA cannot read your game clock. Open the match on this PC to sync."),
    ({}, {"sync": "starting", "offset": None}, ""),
])  # fmt: skip
def test_every_sync_state(running, portal, view, lane, hint) -> None:  # noqa: ANN001
    portal.view.update(view)
    portal.view["lanes"][1].update(lane)
    look(running)
    assert running.sync_hint.text() == hint and running.sync_hint.isHidden() is (hint == "")


def test_a_player_is_not_told_to_hold_their_game_back(running, portal) -> None:  # noqa: ANN001
    running.on_match_state(game(playing=True))
    for lane in portal.view["lanes"]:
        lane.update(sync="behind", offset=-162.2, behind=162.2)
    look(running)
    assert "All good" in running.sync_hint.text() and "162 s later" in running.sync_hint.text()
    portal.view["lanes"][1].update(offset=-170.0, behind=170.0)  # not in step with the others
    look(running)
    assert "170 s behind you" in running.sync_hint.text()


def test_sync_now_sends_the_clock_with_the_fine_adjustment(running, portal, settings) -> None:  # noqa: ANN001
    running.on_match_state(game())
    running.trim.setValue(2.5)
    running.trim.editingFinished.emit()
    idle(running)
    assert settings.threeview.trim_seconds == 2.5
    portal.calls.clear()
    running.sync.click()
    idle(running)
    assert [a for a, _b in portal.controls()] == ["clock", "view_sync"]
    assert portal.controls()[0][1]["trim"] == 2.5


# ── the clock ───────────────────────────────────────────────────────────────
def test_the_clock_goes_out_only_while_the_view_is_claimed(page, claims, portal) -> None:  # noqa: ANN001
    page.on_match_state(game())
    page.hide()
    assert page._clock_timer.isActive()  # also while the tab is not on screen
    page.send_clock()
    idle(page)
    assert [a for a, _b in portal.controls()] == ["clock"]
    claims.change([], ["threeview"])
    assert not page._clock_timer.isActive()
    page.send_clock()
    idle(page)
    assert len(portal.controls()) == 1


def test_clock_report() -> None:
    at = {"game_time_polled_at": 100.0}
    report = clock_report(game(**at), 101.5, -1.0)
    assert report == {"match_id": 77, "game_time": 600.0, "age_ms": 1500, "trim": -1.0}
    assert clock_report(game(**at, game_stalled=True), 105, 0)["age_ms"] == 0
    assert clock_report(game(**at), 111, 0) is None  # the game client is silent
    assert clock_report(game(None, **at), 101, 0) is None
    assert clock_report(game(**at, source="debug"), 101, 0) is None
    assert clock_report(MatchState(), 101, 0) is None


# ── around it ───────────────────────────────────────────────────────────────
def test_a_running_session_is_shown_again(running, make, portal) -> None:  # noqa: ANN001
    portal.view["side"] = "red"
    portal.view["lanes"][0]["player"] = RED[0]
    again = make()
    assert again.node_labels["node3"].text().startswith("node3: in the game")
    assert again.side.currentData() == "red" and again.pickers[0].currentData() == RED[0]
    assert again.stop.isEnabled() and portal.controls() == []


def test_nothing_to_press_without_the_claim_or_the_permission(running, claims, session) -> None:  # noqa: ANN001
    boxes = (running.attach_box, running.lanes_box, running.view_box)
    permit(session, "leaguestream:view")
    running.render_all()
    assert not any(box.isEnabled() for box in boxes) and "Admin" in running.hint.text()
    permit(session, "leaguestream:view", "leaguestream:pov")
    claims.release()
    assert not any(box.isEnabled() for box in boxes) and "Claim" in running.hint.text()
    assert "running" in running.view_status.text()  # still shown


def test_an_unknown_state_attaches_nothing(page, portal) -> None:  # noqa: ANN001
    portal.friends = {node: [PYKE] for node in NODES}
    page.players.setPlainText(PYKE)
    portal.refuse("/threeview", 502, "upstream_failed", "The orchestrator does not answer.")
    look(page)
    assert not page.attach.isEnabled() and "does not answer" in page.error.text()


def test_the_obs_address(page, settings) -> None:  # noqa: ANN001
    settings.threeview.port = 38999
    page.render_all()
    assert "38999/threeview\n" in page.address.text() and "Click Refresh" in page.address.text()
    page.copy.click()
    assert QGuiApplication.clipboard().text() == "http://127.0.0.1:38999/threeview"
    page.feed_server.error = "Port 38999 is taken"
    page.render_all()
    assert "taken" in page.address.text() and not page.copy.isEnabled()


def test_the_help_for_obs(page, settings) -> None:  # noqa: ANN001
    settings.threeview.port = 38999
    page.help.click()
    dialog = page._help
    assert dialog.isVisible() and not dialog.isModal()
    pictures = [x for x in dialog.findChildren(QLabel) if x.accessibleName()]
    assert len(pictures) == 2 and not any(x.pixmap().isNull() for x in pictures)
    dialog.copy.click()
    assert QGuiApplication.clipboard().text() == "http://127.0.0.1:38999/threeview"
    assert dialog.copy.text() == "Copied"
    dialog.close()
    page.help.click()
    assert page._help is dialog and dialog.copy.text() == "Copy OBS address"
    dialog.close()


def test_a_network_that_blocks_the_video(page) -> None:  # noqa: ANN001
    page.feed_server._feed.report("blocked")
    page.render_all()
    assert "UDP port 8189" in page.address.text() and page.copy.isEnabled()
    page.feed_server._feed.report("playing")
    page.render_all()
    assert "Browser Source" in page.address.text()


def test_the_control_tab_serves_obs_for_signed_in_producers_only(qapp, hub, ring) -> None:  # noqa: ANN001
    import socket

    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    settings = AppSettings()
    settings.threeview.port = port
    client = make_client(hub, ring)
    session = HubSession(client)
    control = ControlPage(session, settings=lambda: settings)
    page = control.threeview_page
    index = control.tabs.indexOf(page)
    assert control.tabs.tabText(index) == "Three-lane view"
    assert not control.tabs.isTabVisible(index) and page.feed_server.port is None
    client.sign_in(browser)
    session.changed.emit()
    assert control.tabs.isTabVisible(index) and page.feed_server.port is None
    control._active = True
    control._watcher.start = lambda: None
    control._channels = [CHANNEL]
    session.changed.emit()
    assert page.feed_server.port == port
    page.shutdown()
    assert page.feed_server.port is None
    control.shutdown()


def test_filling_the_list_asks_before_it_replaces_one(page) -> None:  # noqa: ANN001
    page.on_match_state(game())
    page.players.setPlainText("Somebody#ELSE")
    page.confirm = lambda _text: False
    page.fill.click()
    assert page.players.toPlainText() == "Somebody#ELSE"
    page.confirm = lambda _text: True
    page.fill.click()
    assert page.players.toPlainText() == f"{PYKE}\nTop Lane#NA1"


def test_a_typed_list_is_kept_when_the_box_is_left(page, settings) -> None:  # noqa: ANN001
    page.players.setPlainText("Somebody#ELSE")
    QApplication.sendEvent(page.players, QFocusEvent(QEvent.Type.FocusOut))
    assert settings.threeview.players == ["Somebody#ELSE"]
