"""Machines that start and stop by claims, on the Control tab (contract §6.4, §11.6)."""

# ruff: noqa: F811

from __future__ import annotations

from typing import Any

import pytest
from PySide6.QtCore import QEventLoop, Qt, QTimer
from PySide6.QtTest import QTest
from test_claims import CHANNEL, FakeClaimHub, advance, doc, page  # noqa: F401
from test_hub_client import client, clock, hub, ring  # noqa: F401

from league_cast_assist.hub.errors import HubError
from league_cast_assist.ui.control_page import IDLE_RELEASED, ControlPage
from league_cast_assist.ui.power import claim_status, overview

NODES = ["pov-node:node1", "pov-node:node2"]
CLAIM = ["voicebots", "threeview", *NODES]


class PowerHub(FakeClaimHub):
    answer_by: int | None = None

    def request(self, method: str, path: str, json: Any = None, **kw: Any) -> Any:  # noqa: A002
        if path.endswith("/still-here"):
            self.answer_by = None
            answer = super().request("POST", path.replace("still-here", "renew"), json, **kw)
            self.calls[-1] = (method, path, json)
        else:
            answer = super().request(method, path, json, **kw)
        if "claim" in answer:
            answer["claim"]["answer_by"] = self.answer_by
        return answer


@pytest.fixture
def fake() -> PowerHub:
    return PowerHub()


@pytest.fixture(autouse=True)
def beeps(page) -> list[int]:  # noqa: ANN001
    heard: list[int] = []
    page.still_here.beep = lambda: heard.append(1)
    yield heard
    page.still_here.ask(None)


def power(**states: str) -> dict:
    names = {"box": "192.168.1.20"}
    found = [{"name": names.get(n, n), "state": s, "off_at": None} for n, s in states.items()]
    return doc() | {"power": {"machines": found, "held_until": None}, "server_time": 1_000_000}


def settled(page: ControlPage) -> None:
    loop = QEventLoop()
    timer = QTimer()
    timer.timeout.connect(lambda: None if page._call else loop.quit())
    timer.start(10)
    QTimer.singleShot(5000, loop.quit)
    loop.exec()
    timer.stop()
    assert page._call is None


def test_only_the_machines_of_the_claim_are_named() -> None:
    state = power(box="starting", node1="starting", node2="on", node3="failed")
    assert claim_status(state, ["voicebots", f"overlay:{CHANNEL}"]) == ("", False)
    text, bad = claim_status(state, CLAIM)
    assert text == "Starting up: stream server and node1. This takes a few minutes." and not bad
    text, bad = claim_status(power(box="on", node1="stopping", node2="failed"), CLAIM)
    assert bad and text.startswith("Does not start: node2.") and "Switching off: node1." in text
    assert claim_status(power(box="on", node1="on", node2="on"), CLAIM) == ("", False)
    assert claim_status(doc(), CLAIM) == ("", False)  # a hub from before contract 1.8.0


def test_updates_are_shown() -> None:
    state = power(box="on", node1="updating", node2="off")
    text, bad = claim_status(state, CLAIM)
    assert text.startswith("Finishing an update: node1.") and not bad
    node1, node2 = (m for m in state["power"]["machines"] if m["name"].startswith("node"))
    node1["updated_at"] = node2["updated_at"] = 1_797_771_000  # a December day everywhere
    node2["update_error"] = "it does not switch on"
    assert "node1: updating. Last updated Dec 20\n" in overview(state)
    assert overview(state).endswith("The newest update did not work: it does not switch on")


def test_the_page_says_when_machines_start(qapp, page) -> None:  # noqa: ANN001
    page._on_doc(power(box="starting", node1="starting", node2="starting"))
    assert page._power.isHidden()
    page.claim_session.create(CHANNEL, CLAIM)
    qapp.processEvents()
    assert not page._power.isHidden() and "node1 and node2" in page._power.text()
    page._on_doc(power(box="on", node1="on", node2="on"))
    assert page._power.isHidden()


def asked(qapp, page, fake, clock) -> None:  # noqa: ANN001
    page._on_doc(power(box="on", node1="on", node2="on"))
    page.claim_session.create(CHANNEL, CLAIM)
    fake.answer_by = 1_000_300
    advance(page.claim_session, clock, 30)
    qapp.processEvents()


def test_the_question_comes_with_a_sound_and_a_countdown(qapp, page, fake, clock, beeps) -> None:  # noqa: ANN001
    asked(qapp, page, fake, clock)
    window = page.still_here
    assert window.isVisible() and beeps == [1]
    assert window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
    window.now = lambda: 1_000_010
    window.tick()
    assert "in 4:50" in window.text.text() and beeps == [1]
    qapp.processEvents()
    assert window.text.height() >= window.text.heightForWidth(window.text.width())
    window.now = lambda: 1_000_400
    window.tick()
    assert "in 0:00" in window.text.text()
    QTest.keyClick(window, Qt.Key.Key_Escape)
    assert window.isVisible()  # not an answer


def test_the_hubs_clock_counts(qapp, page, fake, clock) -> None:  # noqa: ANN001
    asked(qapp, page, fake, clock)
    assert "in 5:00" in page.still_here.text.text() or "in 4:5" in page.still_here.text.text()


def test_yes_keeps_the_nodes(qapp, page, fake, clock) -> None:  # noqa: ANN001
    asked(qapp, page, fake, clock)
    page.still_here.yes.click()
    settled(page)
    assert ("POST", "/claims/clm_1/still-here", None) in fake.calls
    assert not page.still_here.isVisible() and set(page.claim_session.resources) == set(CLAIM)


def test_no_gives_only_the_nodes_back(qapp, page, fake, clock) -> None:  # noqa: ANN001
    asked(qapp, page, fake, clock)
    fake.answer_by = None
    page.still_here.no.click()
    settled(page)
    assert page.claim_session.resources == ("voicebots",)
    assert not page.still_here.isVisible() and page._banner.isHidden()


def test_a_failed_answer_can_be_given_again(qapp, page, fake, clock) -> None:  # noqa: ANN001
    asked(qapp, page, fake, clock)
    fake.fail = [HubError(503, "unavailable", "Not now.")]
    page.still_here.yes.click()
    settled(page)
    assert page.still_here.isVisible() and page.still_here.yes.isEnabled()


def test_without_an_answer_the_page_says_why(qapp, page, fake, clock) -> None:  # noqa: ANN001
    asked(qapp, page, fake, clock)
    fake.answer_by, fake.resources = None, ["voicebots"]
    advance(page.claim_session, clock, 30)
    qapp.processEvents()
    assert not page.still_here.isVisible()
    assert page._banner.text() == IDLE_RELEASED and not page._banner.isHidden()
    advance(page.claim_session, clock, 30)
    qapp.processEvents()
    assert not page._banner.isHidden()  # a renew does not wipe it
    page.claim_session.change(NODES, [])
    qapp.processEvents()
    assert page._banner.isHidden()


def test_a_claim_of_only_nodes_ends_with_the_reason(qapp, page, fake, clock) -> None:  # noqa: ANN001
    asked(qapp, page, fake, clock)
    fake.fail = [HubError(410, "claim_ended", "The claim has ended (idle).")]
    advance(page.claim_session, clock, 30)
    qapp.processEvents()
    assert not page.still_here.isVisible() and page._banner.text() == IDLE_RELEASED


def test_closing_lca_takes_the_question_away(qapp, page, fake, clock) -> None:  # noqa: ANN001
    asked(qapp, page, fake, clock)
    page.shutdown()
    assert not page.still_here.isVisible()
    assert fake.calls[-1][:2] == ("DELETE", "/claims/clm_1")
