"""The Admin sub-tab against a fake hub admin API."""

# ruff: noqa: F811

from __future__ import annotations

import json
import time
from email.utils import formatdate
from typing import Any

import httpx
import pytest
from PySide6.QtCore import QEventLoop, Qt, QTimer
from test_hub_client import BASE, BUDA, HOME, LOUNGE, browser, ring  # noqa: F401

from league_cast_assist.hub.client import HubClient
from league_cast_assist.hub.token_store import TokenStore
from league_cast_assist.ui.admin_page import NOT_MEMBER, AdminPage
from league_cast_assist.ui.control_page import ControlPage
from league_cast_assist.ui.hub_session import HubSession

OWNER = "185223223892377611"


class AdminHub:
    def __init__(self, scopes: list[str], superadmin: bool) -> None:
        self.scopes = scopes
        self.superadmin = superadmin
        self.calls: list[tuple[str, str, Any]] = []
        self.roles = [{"id": "11", "name": "Producers", "tier": "producer"}]
        self.users = [{"id": "22", "name": "Ana", "tier": "viewer"}]
        self.grants: dict[str, list[dict[str, Any]]] = {"roles": [], "users": []}
        self.testers = {
            LOUNGE["id"]: [
                {"id": "33", "name": "Bo", "shared": False},
                {"id": "44", "name": "", "shared": False},
            ]
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/hub")
        body = json.loads(request.content or b"null")
        if path == "/auth/token":
            now = int(time.time())
            return httpx.Response(
                200,
                headers={"Date": formatdate(now, usegmt=True)},
                json={
                    "access_token": "access-secret",
                    "access_expires_at": now + 600,
                    "refresh_token": "rt_secret",
                    "refresh_expires_at": now + 86400,
                    "user": {
                        "id": BUDA, "name": "BigBuda", "server": HOME["id"], "tier": "admin",
                        "scopes": self.scopes, "servers": [HOME], "superadmin": self.superadmin,
                    },
                },
            )  # fmt: skip
        self.calls.append((request.method, path, body))
        method = request.method
        if path == "/admin/tiers":
            doc = {"roles": self.roles, "users": self.users, "superadmins": [OWNER]}
            return httpx.Response(200, json={**doc, "grants": self.grants})
        if path == "/admin/roles":
            return httpx.Response(200, json=[{"id": "11", "name": "Producers"},
                                             {"id": "12", "name": "Casters"}])  # fmt: skip
        if path == "/admin/claims":
            claim = {"id": "clm_9", "name": "Ana", "channel": "thearchiveslol",
                     "resources": ["voicebots"], "via": "lca",
                     "expires_at": int(time.time()) + 80}  # fmt: skip
            return httpx.Response(200, json={"claims": [claim]})
        if path == "/owner/testers":
            servers = [{"id": LOUNGE["id"], "name": LOUNGE["name"],
                        "testers": self.testers[LOUNGE["id"]]}]  # fmt: skip
            return httpx.Response(200, json={"servers": servers})
        kind, _, key = path.rpartition("/")
        if kind == "/admin/tiers/roles":
            self.roles = [r for r in self.roles if r["id"] != key]
            if method == "PUT":
                self.roles.append({"id": key, "name": "", "tier": body["tier"]})
            return httpx.Response(200, json={"ok": True})
        if kind == "/admin/tiers/users":
            self.users = [u for u in self.users if u["id"] != key]
            if method == "PUT":
                self.users.append({"id": key, "name": "", "tier": body["tier"]})
            return httpx.Response(200, json={"ok": True})
        if kind.startswith("/admin/grants/"):
            rows = self.grants[kind.rsplit("/", 1)[1]]
            rows[:] = [g for g in rows if g["id"] != key]
            if body["scopes"]:
                rows.append({"id": key, "name": "", "scopes": body["scopes"]})
            return httpx.Response(200, json={"ok": True})
        if kind.startswith("/owner/testers/"):
            server = kind.rsplit("/", 1)[1]
            rows = [t for t in self.testers[server] if t["id"] != key]
            if method == "PUT":
                rows.append({"id": key, "name": "", "shared": body["shared"]})
            self.testers[server] = rows
            return httpx.Response(200, json={"ok": True})
        if path == "/owner/power/hold":
            return httpx.Response(200, json={"ok": True, "held_until": None})
        if path.endswith("/force-release"):
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(path)

    def changes(self) -> list[tuple[str, str, Any]]:
        return [c for c in self.calls if c[0] != "GET"]


def signed_in(hub: AdminHub, ring) -> HubSession:  # noqa: ANN001
    client = HubClient(BASE, TokenStore(ring), httpx.Client(transport=httpx.MockTransport(hub)))
    client.sign_in(browser)
    return HubSession(client)


def idle(page: AdminPage) -> None:
    loop = QEventLoop()
    timer = QTimer()
    timer.timeout.connect(lambda: None if page.busy else loop.quit())
    timer.start(10)
    QTimer.singleShot(5000, loop.quit)
    loop.exec()
    timer.stop()
    assert not page.busy


@pytest.fixture
def admin_hub() -> AdminHub:
    return AdminHub(["hub:claim", "hub:admin"], superadmin=False)


@pytest.fixture
def owner_hub() -> AdminHub:
    return AdminHub(["hub:claim", "hub:admin"], superadmin=True)


def opened(qapp, hub: AdminHub, ring) -> AdminPage:  # noqa: ANN001
    page = AdminPage(signed_in(hub, ring))
    page.confirm = lambda _text: True  # type: ignore[method-assign]
    page.refresh()
    idle(page)
    return page


def select(table, row: int) -> None:  # noqa: ANN001
    table.selectRow(row)


def texts(table, column: int) -> list[str]:  # noqa: ANN001
    return [table.item(r, column).text() for r in range(table.rowCount())]


def test_hidden_without_hub_admin(qapp, ring) -> None:  # noqa: ANN001
    hub = AdminHub(["hub:claim"], superadmin=False)
    control = ControlPage(signed_in(hub, ring))
    assert not control.tabs.isTabVisible(control.tabs.indexOf(control.admin_page))
    control.admin_page.refresh()
    assert not control.admin_page.busy and hub.calls == []
    control.claim_session.close()


def test_shown_with_hub_admin_and_refreshed_on_open(qapp, ring, admin_hub) -> None:  # noqa: ANN001
    control = ControlPage(signed_in(admin_hub, ring))
    index = control.tabs.indexOf(control.admin_page)
    assert control.tabs.isTabVisible(index)
    control.tabs.setCurrentIndex(index)
    idle(control.admin_page)
    assert ("GET", "/admin/tiers", None) in admin_hub.calls
    control.claim_session.close()


def test_add_and_remove_role(qapp, ring, admin_hub) -> None:  # noqa: ANN001
    page = opened(qapp, admin_hub, ring)
    assert texts(page.roles_table, 0) == ["Producers"]
    page._role_pick.setCurrentIndex(1)  # Casters
    page._role_tier.setCurrentText("viewer")
    page._add_role.click()
    idle(page)
    assert ("PUT", "/admin/tiers/roles/12", {"tier": "viewer"}) in admin_hub.changes()
    assert page.roles_table.rowCount() == 2
    select(page.roles_table, 0)
    page._remove_role.click()
    idle(page)
    assert ("DELETE", "/admin/tiers/roles/11", None) in admin_hub.changes()
    assert page.roles_table.rowCount() == 1


def test_add_and_remove_user_and_superadmins_read_only(qapp, ring, admin_hub) -> None:  # noqa: ANN001
    page = opened(qapp, admin_hub, ring)
    assert texts(page.users_table, 1) == ["22", OWNER]
    owner_row = page.users_table.item(1, 0)
    assert not owner_row.flags() & Qt.ItemFlag.ItemIsSelectable
    page._user_id.setText("55")
    page._user_tier.setCurrentText("producer")
    page._add_user.click()
    idle(page)
    assert ("PUT", "/admin/tiers/users/55", {"tier": "producer"}) in admin_hub.changes()
    page.users_table.selectRow(page.users_table.rowCount() - 1)  # the superadmin row
    page._remove_user.click()
    assert not page.busy  # nothing to remove: superadmins cannot be selected
    select(page.users_table, 0)
    page._remove_user.click()
    idle(page)
    assert ("DELETE", "/admin/tiers/users/22", None) in admin_hub.changes()


def test_set_and_remove_grants(qapp, ring, admin_hub) -> None:  # noqa: ANN001
    page = opened(qapp, admin_hub, ring)
    page._grant_role.setCurrentIndex(1)  # Casters
    page._set_role_grant.click()
    assert admin_hub.changes() == [] and not page._error.isHidden()  # nothing ticked

    page._grant_boxes["leaguestream:solo"].setChecked(True)
    page._set_role_grant.click()
    idle(page)
    page._grant_boxes["leaguestream:replay"].setChecked(True)
    page._grant_user.setText("55")
    page._set_user_grant.click()
    idle(page)
    both = {"scopes": ["leaguestream:solo", "leaguestream:replay"]}
    assert admin_hub.changes() == [
        ("PUT", "/admin/grants/roles/12", {"scopes": ["leaguestream:solo"]}),
        ("PUT", "/admin/grants/users/55", both),
    ]
    assert texts(page.grants_table, 1) == ["12", "55"]
    assert texts(page.grants_table, 2) == ["AutoStream", "AutoStream, Instant replays"]

    select(page.grants_table, 1)
    page._remove_grant.click()
    idle(page)
    assert admin_hub.changes()[-1] == ("PUT", "/admin/grants/users/55", {"scopes": []})
    assert texts(page.grants_table, 1) == ["12"]


def test_remove_asks_first(qapp, ring, admin_hub) -> None:  # noqa: ANN001
    page = opened(qapp, admin_hub, ring)
    page.confirm = lambda _text: False  # type: ignore[method-assign]
    select(page.users_table, 0)
    page._remove_user.click()
    assert admin_hub.changes() == []


def test_bad_discord_id_is_refused(qapp, ring, admin_hub) -> None:  # noqa: ANN001
    page = opened(qapp, admin_hub, ring)
    page._user_id.setText("ana")
    page._add_user.click()
    assert admin_hub.changes() == []
    assert not page._error.isHidden()


def test_testers_absent_for_admins_who_are_not_superadmins(qapp, ring, admin_hub) -> None:  # noqa: ANN001
    page = opened(qapp, admin_hub, ring)
    assert page._testers_box.isHidden()
    assert not any(path.startswith("/owner/") for _m, path, _b in admin_hub.calls)


def test_add_tick_and_remove_a_tester(qapp, ring, owner_hub) -> None:  # noqa: ANN001
    page = opened(qapp, owner_hub, ring)
    assert not page._testers_box.isHidden()
    assert page._tester_server.currentText() == LOUNGE["name"]
    assert texts(page.testers_table, 0) == ["Bo", NOT_MEMBER]

    page._tester_id.setText("66")
    page._add_tester.click()
    idle(page)
    assert ("PUT", f"/owner/testers/{LOUNGE['id']}/66", {"shared": False}) in owner_hub.changes()

    asked: list[str] = []
    page.confirm = lambda text: asked.append(text) or True  # type: ignore[method-assign]
    page.testers_table.item(0, 2).setCheckState(Qt.CheckState.Checked)
    idle(page)
    assert asked and "shared with real broadcasts" in asked[0]
    assert ("PUT", f"/owner/testers/{LOUNGE['id']}/33", {"shared": True}) in owner_hub.changes()

    page.testers_table.item(0, 2).setCheckState(Qt.CheckState.Unchecked)
    idle(page)
    assert len(asked) == 1  # taking it away needs no confirm
    select(page.testers_table, 0)
    page._remove_tester.click()
    idle(page)
    assert owner_hub.changes()[-1][0] == "DELETE"


def test_declined_tick_is_undone(qapp, ring, owner_hub) -> None:  # noqa: ANN001
    page = opened(qapp, owner_hub, ring)
    page.confirm = lambda _text: False  # type: ignore[method-assign]
    item = page.testers_table.item(0, 2)
    item.setCheckState(Qt.CheckState.Checked)
    assert item.checkState() == Qt.CheckState.Unchecked
    assert owner_hub.changes() == []


def test_force_release_sends_the_reason(qapp, ring, admin_hub) -> None:  # noqa: ANN001
    page = opened(qapp, admin_hub, ring)
    assert texts(page.claims_table, 0) == ["Ana"]
    select(page.claims_table, 0)
    page.ask_reason = lambda: "  laptop died "  # type: ignore[method-assign]
    page._force.click()
    idle(page)
    assert ("POST", "/claims/clm_9/force-release", {"reason": "laptop died"}) in admin_hub.changes()


@pytest.mark.parametrize("reason", ["", "  ", "ab", "x" * 201])
def test_force_release_needs_a_reason(qapp, ring, admin_hub, reason) -> None:  # noqa: ANN001
    page = opened(qapp, admin_hub, ring)
    select(page.claims_table, 0)
    page.ask_reason = lambda: reason  # type: ignore[method-assign]
    page._force.click()
    assert admin_hub.changes() == []
    assert not page._error.isHidden()


def test_a_superadmin_can_keep_the_machines_on(qapp, owner_hub, ring) -> None:  # noqa: ANN001
    page = opened(qapp, owner_hub, ring)
    assert not page._power_box.isHidden()
    page._hold_hours.setCurrentIndex(page._hold_hours.findData(4))
    page._hold.click()
    idle(page)
    page._unhold.click()
    idle(page)
    assert owner_hub.changes() == [
        ("PUT", "/owner/power/hold", {"hours": 4}),
        ("PUT", "/owner/power/hold", {"hours": 0}),
    ]
    machines = [
        {"name": "192.168.1.20", "state": "on", "off_at": None},
        {"name": "node1", "state": "on", "off_at": 1797801800},
    ]
    page.show_power({"power": {"machines": machines, "held_until": 1797801800}})
    assert page.power_text.text().startswith("stream server: on\nnode1: on, switches off at ")
    assert page.hold_text.text().startswith("Kept on until ")


def test_an_admin_does_not_see_the_power_switch(qapp, admin_hub, ring) -> None:  # noqa: ANN001
    assert opened(qapp, admin_hub, ring)._power_box.isHidden()
