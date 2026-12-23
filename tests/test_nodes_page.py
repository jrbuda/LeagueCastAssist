"""The Nodes tab, against the fake portal."""

# ruff: noqa: F811

from __future__ import annotations

import pytest
from test_autostream import (  # noqa: F401
    FakePortal,
    api,
    claims,
    idle,
    permit,
    portal,
    refresh,
    session,
)
from test_claims import CHANNEL
from test_hub_client import browser, hub, make_client, ring  # noqa: F401

from league_cast_assist.hub.errors import HubError
from league_cast_assist.ui.control_page import ControlPage
from league_cast_assist.ui.hub_session import HubSession
from league_cast_assist.ui.nodes_page import NodesPage


def recovery(portal: FakePortal, node: str, phase: str, message: str) -> None:
    portal.answers[f"/nodes/{node}/recover"] = (
        200, {"node": node, "recovery": {"action": "client", "phase": phase, "message": message}},
    )  # fmt: skip


@pytest.fixture
def page(session, claims, api, portal):  # noqa: ANN001, ANN201
    permit(session, "leaguestream:view", "leaguestream:pov")
    claims.create(CHANNEL, ["pov-node:node1", "pov-node:node2"])
    page = NodesPage(session, claims, client=api)
    claims._on_change = page.render_all
    page.on_hub_changed()
    page.show()
    page._timer.stop()
    idle(page)
    yield page
    page.shutdown()
    idle(page)
    page.hide()
    page.deleteLater()


@pytest.mark.parametrize(("action", "asks"), [("agent", False), ("client", True), ("reboot", True)])
def test_recovery_asks_before_it_costs_a_game(page, portal, action, asks) -> None:  # noqa: ANN001
    asked: list[str] = []
    page.confirm = lambda text: asked.append(text) or False
    page.buttons[("node1", action)].click()
    idle(page)
    assert bool(asked) is asks and len(portal.posts()) == (0 if asks else 1)
    page.confirm = lambda _text: True
    page.buttons[("node1", action)].click()
    idle(page)
    assert portal.posts()[-1] == ("/control/node_recover", {"node": "node1", "action": action})


def test_a_recovery_is_followed(page, portal) -> None:  # noqa: ANN001
    recovery(portal, "node1", "running", "client started")
    refresh(page)
    assert "Restart League: client started" in page.labels["node1"].text()
    assert not page.buttons[("node1", "reboot")].isEnabled()
    assert page.buttons[("node2", "reboot")].isEnabled()
    text = "Vanguard does not start; only a reboot clears that"
    recovery(portal, "node1", "failed", text)
    refresh(page)
    assert text in page.labels["node1"].text()
    assert page.buttons[("node1", "reboot")].isEnabled()


def test_only_claimed_nodes_and_only_with_the_permission(page, session, claims) -> None:  # noqa: ANN001
    assert not page.buttons[("node3", "agent")].isEnabled()
    assert ("spare", "agent") not in page.buttons
    permit(session, "leaguestream:view")
    page.render_all()
    assert not page.buttons[("node1", "agent")].isEnabled()
    permit(session, "leaguestream:view", "leaguestream:pov")
    claims.release()
    page.render_all()
    assert not page.buttons[("node1", "agent")].isEnabled()
    assert not page.hint.isHidden()


def test_a_dead_node_can_still_be_recovered(page, portal) -> None:  # noqa: ANN001
    portal.refuse("/nodes/node1/recover", 502, "upstream_failed", "no answer")
    refresh(page)
    assert page.buttons[("node1", "agent")].isEnabled()
    portal.refuse("/control/node_recover", 409, "service_busy", "Already being recovered.")
    page.buttons[("node1", "agent")].click()
    idle(page)
    assert "Already being recovered." in page.error.text()
    portal.offline = True
    refresh(page)
    assert page.labels["node1"].text().startswith("node1: unknown")
    assert page.buttons[("node1", "reboot")].isEnabled()


def test_a_name_from_the_server_cannot_change_the_address(api, portal) -> None:  # noqa: ANN001
    with pytest.raises(HubError):
        api.friends("../state")
    assert all(path != "/state" for _m, path, _b, _t in portal.calls)


def test_the_control_tab_has_it_for_signed_in_users_only(qapp, hub, ring) -> None:  # noqa: ANN001
    client = make_client(hub, ring)
    session = HubSession(client)
    control = ControlPage(session)
    index = control.tabs.indexOf(control.nodes_page)
    assert control.tabs.tabText(index) == "Nodes" and not control.tabs.isTabVisible(index)
    client.sign_in(browser)
    session.changed.emit()
    assert control.tabs.isTabVisible(index) and control.nodes_page.workers == []
    control.nodes_page.shutdown()
    control.shutdown()
