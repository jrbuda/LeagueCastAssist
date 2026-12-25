"""The Admin sub-tab: tiers, grants, live claims and testers (contract §4.3, §4.4)."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from league_cast_assist.hub.claims import resource_label
from league_cast_assist.ui.hints import muted
from league_cast_assist.ui.hub_session import HubCall, HubSession
from league_cast_assist.ui.power import clock_text, overview

TIERS = ("viewer", "producer", "admin")  # "none" is the same as no row: use Remove
SHARED = "Can use live overlays, AutoStream and nodes"
GRANTS = (("leaguestream:solo", "AutoStream"), ("leaguestream:replay", "Instant replays"))
NOT_MEMBER = "not in this server"
HOLD_HOURS = (1, 2, 4, 8, 12, 24)
REASON_MIN, REASON_MAX = 3, 200
FIND_ID = (
    "In Discord: Settings → Advanced → Developer Mode on. "
    "Then right-click the person and choose Copy User ID."
)


def is_admin(hub: HubSession) -> bool:
    user = hub.client.user
    return user is not None and "hub:admin" in user.scopes


def _table(headers: list[str]) -> QTableWidget:
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.verticalHeader().setVisible(False)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    table.setMinimumHeight(120)
    return table


def _cell(text: str, key: str | None = None, *, selectable: bool = True) -> QTableWidgetItem:
    item = QTableWidgetItem(text)
    if key is not None:
        item.setData(Qt.ItemDataRole.UserRole, key)
    if not selectable:
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
    return item


class AdminPage(QWidget):
    def __init__(self, hub: HubSession, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hub = hub
        self._queue: list[tuple[Callable[[], Any], Callable[[Any], object] | None]] = []
        self._call: HubCall | None = None
        self._testers: list[dict[str, Any]] = []
        self._filling = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll)
        body = QWidget()
        scroll.setWidget(body)
        layout = QVBoxLayout(body)

        self._error = QLabel()
        self._error.setTextFormat(Qt.TextFormat.PlainText)
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color:#ff8a8a;")
        self._error.hide()
        layout.addWidget(self._error)

        layout.addWidget(self._build_tiers())
        layout.addWidget(self._build_grants())
        layout.addWidget(self._build_claims())
        self._power_box = self._build_power()
        layout.addWidget(self._power_box)
        self._testers_box = self._build_testers()
        layout.addWidget(self._testers_box)
        layout.addStretch(1)
        self._testers_box.setVisible(False)
        self._power_box.setVisible(False)
        self.show_power(None)

    # ── layout ─────────────────────────────────────────────────────────────
    def _tier_combo(self) -> QComboBox:
        combo = QComboBox()
        combo.addItems(TIERS)
        return combo

    def _build_tiers(self) -> QGroupBox:
        box = QGroupBox("Who may do what in The Archives")
        layout = QVBoxLayout(box)
        layout.addWidget(
            muted(
                "viewer: can look. producer: can also claim and control. admin: can also use "
                "this page. Anyone without a tier has no access."
            )
        )

        layout.addWidget(QLabel("By Discord role"))
        self.roles_table = _table(["Role", "Tier"])
        layout.addWidget(self.roles_table)
        row = QHBoxLayout()
        self._role_pick = QComboBox()
        self._role_pick.setMinimumContentsLength(16)
        self._role_tier = self._tier_combo()
        self._add_role = QPushButton("Add role")
        self._add_role.clicked.connect(self._add_role_clicked)
        self._remove_role = QPushButton("Remove")
        self._remove_role.clicked.connect(self._remove_role_clicked)
        for widget in (self._role_pick, self._role_tier, self._add_role, self._remove_role):
            row.addWidget(widget)
        row.addStretch(1)
        layout.addLayout(row)

        layout.addWidget(QLabel("By person (this counts instead of their roles)"))
        self.users_table = _table(["Name", "Discord id", "Tier"])
        layout.addWidget(self.users_table)
        row = QHBoxLayout()
        self._user_id = QLineEdit()
        self._user_id.setPlaceholderText("Discord id")
        self._user_id.setToolTip(FIND_ID)
        self._user_id.setMinimumWidth(180)  # a whole id fits
        self._user_tier = self._tier_combo()
        self._add_user = QPushButton("Add user")
        self._add_user.clicked.connect(self._add_user_clicked)
        self._remove_user = QPushButton("Remove")
        self._remove_user.clicked.connect(self._remove_user_clicked)
        for widget in (self._user_id, self._user_tier, self._add_user, self._remove_user):
            row.addWidget(widget)
        row.addStretch(1)
        layout.addLayout(row)
        return box

    def _build_grants(self) -> QGroupBox:
        box = QGroupBox("Extra permissions in The Archives")
        layout = QVBoxLayout(box)
        layout.addWidget(
            muted("A producer can use these only when you give them here. Admins always can.")
        )
        self.grants_table = _table(["Role or user", "Discord id", "May use"])
        layout.addWidget(self.grants_table)
        row = QHBoxLayout()
        self._grant_boxes = {scope: QCheckBox(label) for scope, label in GRANTS}
        for tick in self._grant_boxes.values():
            row.addWidget(tick)
        row.addStretch(1)
        layout.addLayout(row)
        row = QHBoxLayout()
        self._grant_role = QComboBox()
        self._grant_role.setMinimumContentsLength(16)
        self._set_role_grant = QPushButton("Set for role")
        self._set_role_grant.clicked.connect(self._set_role_grant_clicked)
        self._grant_user = QLineEdit()
        self._grant_user.setPlaceholderText("Discord id")
        self._grant_user.setToolTip(FIND_ID)
        self._grant_user.setMinimumWidth(180)  # a whole id fits
        self._set_user_grant = QPushButton("Set for user")
        self._set_user_grant.clicked.connect(self._set_user_grant_clicked)
        self._remove_grant = QPushButton("Remove")
        self._remove_grant.clicked.connect(self._remove_grant_clicked)
        for widget in (
            self._grant_role, self._set_role_grant,
            self._grant_user, self._set_user_grant, self._remove_grant,
        ):  # fmt: skip
            row.addWidget(widget)
        row.addStretch(1)
        layout.addLayout(row)
        return box

    def _build_claims(self) -> QGroupBox:
        box = QGroupBox("Claimed now")
        layout = QVBoxLayout(box)
        self.claims_table = _table(["Who", "Channel", "What", "From", "Ends"])
        self.claims_table.horizontalHeaderItem(4).setToolTip(
            "Starts again at 90 s every time the app reports in, so it only ends when it stops"
        )
        layout.addWidget(self.claims_table)
        row = QHBoxLayout()
        self._force = QPushButton("Force release")
        self._force.setToolTip("Takes the claim away from the person in the selected row")
        self._force.clicked.connect(self._force_clicked)
        self._refresh = QPushButton("Refresh")
        self._refresh.clicked.connect(self.refresh)
        row.addWidget(self._force)
        row.addWidget(self._refresh)
        row.addStretch(1)
        layout.addLayout(row)
        return box

    def _build_power(self) -> QGroupBox:
        box = QGroupBox("Nodes and stream server (superadmins only)")
        layout = QVBoxLayout(box)
        self.power_text = QLabel()
        self.power_text.setTextFormat(Qt.TextFormat.PlainText)
        self.power_text.setWordWrap(True)
        layout.addWidget(self.power_text)
        self.hold_text = QLabel()
        self.hold_text.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.hold_text)
        row = QHBoxLayout()
        self._hold_hours = QComboBox()
        for hours in HOLD_HOURS:
            self._hold_hours.addItem(f"{hours} hour{'s' if hours > 1 else ''}", hours)
        self._hold = QPushButton("Switch on and keep on")
        self._hold.clicked.connect(lambda: self._hold_for(self._hold_hours.currentData()))
        self._unhold = QPushButton("Stop keeping on")
        self._unhold.clicked.connect(lambda: self._hold_for(0))
        for widget in (self._hold_hours, self._hold, self._unhold):
            row.addWidget(widget)
        row.addStretch(1)
        layout.addLayout(row)
        return box

    def _hold_for(self, hours: int) -> None:
        self._change("PUT", "/owner/power/hold", {"hours": hours})

    def show_power(self, doc: dict[str, Any] | None) -> None:
        """Each new resource document (contract §6.2)."""
        self.power_text.setText(overview(doc))
        until = ((doc or {}).get("power") or {}).get("held_until")
        self.hold_text.setText(
            f"Kept on until {clock_text(until)}."
            if until
            else "They switch on with a claim, and off 30 minutes after the last use.\n"
            "They update and restart on Thursdays at 4:30 AM Pacific time."
        )

    def _build_testers(self) -> QGroupBox:
        box = QGroupBox("Testers on the test servers (superadmins only)")
        layout = QVBoxLayout(box)
        self._tester_server = QComboBox()
        self._tester_server.currentIndexChanged.connect(lambda _i: self._fill_testers())
        layout.addWidget(self._tester_server)
        self.testers_table = _table(["Name", "Discord id", SHARED])
        self.testers_table.itemChanged.connect(self._tester_item_changed)
        layout.addWidget(self.testers_table)
        row = QHBoxLayout()
        self._tester_id = QLineEdit()
        self._tester_id.setPlaceholderText("Discord id")
        self._tester_id.setToolTip(FIND_ID)
        self._tester_id.setMinimumWidth(180)  # a whole id fits
        self._add_tester = QPushButton("Add tester")
        self._add_tester.clicked.connect(self._add_tester_clicked)
        self._remove_tester = QPushButton("Remove")
        self._remove_tester.clicked.connect(self._remove_tester_clicked)
        for widget in (self._tester_id, self._add_tester, self._remove_tester):
            row.addWidget(widget)
        row.addStretch(1)
        layout.addLayout(row)
        return box

    # ── asking the user (replaced in tests) ────────────────────────────────
    def confirm(self, text: str) -> bool:
        answer = QMessageBox.question(self, "Admin", text)
        return answer == QMessageBox.StandardButton.Yes

    def ask_reason(self) -> str | None:
        text, ok = QInputDialog.getText(
            self, "Force release", f"Reason ({REASON_MIN} to {REASON_MAX} characters):"
        )
        return text if ok else None

    # ── loading ────────────────────────────────────────────────────────────
    @property
    def worker(self) -> HubCall | None:
        return self._call

    @property
    def busy(self) -> bool:
        return self._call is not None or bool(self._queue)

    def refresh(self) -> None:
        """Reloads every table this user may see."""
        if not is_admin(self._hub):
            return
        request = self._hub.client.request
        self._run(lambda: request("GET", "/admin/tiers"), self._fill_tiers)
        self._run(lambda: request("GET", "/admin/roles"), self._fill_role_pick)
        self._run(lambda: request("GET", "/admin/claims"), self._fill_claims)
        superadmin = self._hub.client.superadmin
        self._testers_box.setVisible(superadmin)
        self._power_box.setVisible(superadmin)
        if superadmin:
            self._run(lambda: request("GET", "/owner/testers"), self._take_testers)

    def _change(self, method: str, path: str, body: dict[str, Any] | None = None) -> None:
        """A change, then every table again."""
        request = self._hub.client.request
        kwargs = {} if body is None else {"json": body}
        self._run(lambda: request(method, path, **kwargs), lambda _r: self.refresh())

    def _run(self, call: Callable[[], Any], then: Callable[[Any], object] | None) -> None:
        self._queue.append((call, then))
        if self._call is None:
            self._next()

    def _next(self) -> None:
        if not self._queue:
            self._set_enabled(True)
            return
        call, then = self._queue.pop(0)
        result: dict[str, Any] = {}

        def work() -> None:
            result["value"] = call()

        self._call = HubCall(work)
        self._call.finished.connect(lambda: self._finished(result, then))
        self._set_enabled(False)
        self._call.start()

    def _finished(self, result: dict[str, Any], then: Callable[[Any], object] | None) -> None:
        call, self._call = self._call, None
        if call is not None:
            call.wait()
            call.deleteLater()
            if not isValid(self):  # LCA was closed meanwhile
                return
            if call.error:
                self._show_error(call.error)
                self._queue.clear()  # the rest of a refresh after a failed change is moot
            elif then is not None:
                self._show_error("")
                then(result.get("value"))  # may queue more, and start the next itself
        if self._call is None:
            self._next()

    def _show_error(self, text: str) -> None:
        self._error.setText(text)
        self._error.setVisible(bool(text))

    def _set_enabled(self, enabled: bool) -> None:
        for button in (
            self._add_role, self._remove_role, self._add_user, self._remove_user,
            self._set_role_grant, self._set_user_grant, self._remove_grant,
            self._force, self._refresh, self._add_tester, self._remove_tester,
            self._hold, self._unhold,
        ):  # fmt: skip
            button.setEnabled(enabled)

    # ── filling the tables ─────────────────────────────────────────────────
    def _fill_tiers(self, doc: dict[str, Any]) -> None:
        self.roles_table.setRowCount(0)
        for role in doc.get("roles", []):
            r = self.roles_table.rowCount()
            self.roles_table.insertRow(r)
            self.roles_table.setItem(r, 0, _cell(role.get("name") or role["id"], role["id"]))
            self.roles_table.setItem(r, 1, _cell(role["tier"]))

        self.users_table.setRowCount(0)
        for user in doc.get("users", []):
            r = self.users_table.rowCount()
            self.users_table.insertRow(r)
            self.users_table.setItem(r, 0, _cell(user.get("name") or "", user["id"]))
            self.users_table.setItem(r, 1, _cell(user["id"]))
            self.users_table.setItem(r, 2, _cell(user["tier"]))
        for user_id in doc.get("superadmins", []):  # read-only: set in the hub's config
            r = self.users_table.rowCount()
            self.users_table.insertRow(r)
            self.users_table.setItem(r, 0, _cell("superadmin", selectable=False))
            self.users_table.setItem(r, 1, _cell(user_id, selectable=False))
            self.users_table.setItem(r, 2, _cell("admin (fixed)", selectable=False))

        labels = dict(GRANTS)
        self.grants_table.setRowCount(0)
        for kind in ("roles", "users"):
            for grant in (doc.get("grants") or {}).get(kind, []):
                r = self.grants_table.rowCount()
                self.grants_table.insertRow(r)
                name = grant.get("name") or grant["id"]
                key = f"{kind}/{grant['id']}"
                self.grants_table.setItem(r, 0, _cell(name, key))
                self.grants_table.setItem(r, 1, _cell(grant["id"]))
                may_use = ", ".join(labels.get(s, s) for s in grant["scopes"])
                self.grants_table.setItem(r, 2, _cell(may_use))

    def _fill_role_pick(self, roles: list[dict[str, str]]) -> None:
        for pick in (self._role_pick, self._grant_role):
            pick.clear()
            for role in roles:
                pick.addItem(role["name"], role["id"])

    def _fill_claims(self, doc: dict[str, Any]) -> None:
        self.claims_table.setRowCount(0)
        now = time.time()
        for claim in doc.get("claims", []):
            r = self.claims_table.rowCount()
            self.claims_table.insertRow(r)
            left = max(0, int(claim.get("expires_at", now) - now))
            cells = [
                _cell(claim.get("name", ""), claim["id"]),
                _cell(claim.get("channel", "")),
                _cell(", ".join(map(resource_label, claim.get("resources", [])))),
                _cell("LCA" if claim.get("via") == "lca" else "web page"),
                _cell(f"in {left} s"),
            ]
            for column, item in enumerate(cells):
                item.setToolTip(item.text())  # long resource lists are cut off
                self.claims_table.setItem(r, column, item)

    def _take_testers(self, doc: dict[str, Any]) -> None:
        self._testers = list(doc.get("servers", []))
        current = self._tester_server.currentData()
        self._tester_server.blockSignals(True)
        self._tester_server.clear()
        for server in self._testers:
            self._tester_server.addItem(server["name"] or server["id"], server["id"])
        index = self._tester_server.findData(current)
        self._tester_server.setCurrentIndex(max(index, 0))
        self._tester_server.blockSignals(False)
        self._fill_testers()

    def _fill_testers(self) -> None:
        server_id = self._tester_server.currentData()
        server = next((s for s in self._testers if s["id"] == server_id), None)
        self._filling = True
        self.testers_table.setRowCount(0)
        for tester in (server or {}).get("testers", []):
            r = self.testers_table.rowCount()
            self.testers_table.insertRow(r)
            self.testers_table.setItem(r, 0, _cell(tester.get("name") or NOT_MEMBER, tester["id"]))
            self.testers_table.setItem(r, 1, _cell(tester["id"]))
            shared = QTableWidgetItem()
            shared.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            on = bool(tester.get("shared"))
            shared.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
            shared.setData(Qt.ItemDataRole.UserRole, tester["id"])
            self.testers_table.setItem(r, 2, shared)
        self._filling = False

    # ── actions ────────────────────────────────────────────────────────────
    def _selected(self, table: QTableWidget) -> tuple[str, str] | None:
        """``(key, label)`` of the selected row, if it may be changed."""
        rows = table.selectionModel().selectedRows()
        if not rows:
            self._show_error("Select a row in the table first.")
            return None
        item = table.item(rows[0].row(), 0)
        key = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return (str(key), item.text()) if key else None

    def _add_role_clicked(self) -> None:
        role_id = self._role_pick.currentData()
        if role_id:
            tier = self._role_tier.currentText()
            self._change("PUT", f"/admin/tiers/roles/{role_id}", {"tier": tier})

    def _remove_role_clicked(self) -> None:
        picked = self._selected(self.roles_table)
        if picked and self.confirm(f"Remove the tier of the role {picked[1]}?"):
            self._change("DELETE", f"/admin/tiers/roles/{picked[0]}")

    def _valid_id(self, field: QLineEdit) -> str | None:
        user_id = field.text().strip()
        if not user_id.isdigit():
            self._show_error("A Discord id is a number, like 185223223892377611.")
            return None
        return user_id

    def _add_user_clicked(self) -> None:
        user_id = self._valid_id(self._user_id)
        if user_id:
            tier = self._user_tier.currentText()
            self._change("PUT", f"/admin/tiers/users/{user_id}", {"tier": tier})
            self._user_id.clear()

    def _remove_user_clicked(self) -> None:
        picked = self._selected(self.users_table)
        if picked and self.confirm(f"Remove the tier of {picked[1] or picked[0]}?"):
            self._change("DELETE", f"/admin/tiers/users/{picked[0]}")

    def _set_grant(self, target: str) -> bool:
        scopes = [scope for scope, tick in self._grant_boxes.items() if tick.isChecked()]
        if not scopes:
            self._show_error("Tick what to allow first. Use Remove to take a grant away.")
            return False
        self._change("PUT", f"/admin/grants/{target}", {"scopes": scopes})
        return True

    def _set_role_grant_clicked(self) -> None:
        role_id = self._grant_role.currentData()
        if role_id:
            self._set_grant(f"roles/{role_id}")

    def _set_user_grant_clicked(self) -> None:
        user_id = self._valid_id(self._grant_user)
        if user_id and self._set_grant(f"users/{user_id}"):
            self._grant_user.clear()

    def _remove_grant_clicked(self) -> None:
        picked = self._selected(self.grants_table)
        if picked and self.confirm(f"Remove the grants of {picked[1]}?"):
            self._change("PUT", f"/admin/grants/{picked[0]}", {"scopes": []})

    def _force_clicked(self) -> None:
        picked = self._selected(self.claims_table)
        if not picked:
            return
        reason = self.ask_reason()
        if reason is None:
            return
        reason = reason.strip()
        if not REASON_MIN <= len(reason) <= REASON_MAX:
            self._show_error(f"The reason must be {REASON_MIN} to {REASON_MAX} characters.")
            return
        self._change("POST", f"/claims/{picked[0]}/force-release", {"reason": reason})

    def _add_tester_clicked(self) -> None:
        server_id = self._tester_server.currentData()
        user_id = self._valid_id(self._tester_id)
        if server_id and user_id:
            self._change("PUT", f"/owner/testers/{server_id}/{user_id}", {"shared": False})
            self._tester_id.clear()

    def _remove_tester_clicked(self) -> None:
        server_id = self._tester_server.currentData()
        picked = self._selected(self.testers_table)
        name = self._tester_server.currentText()
        if server_id and picked and self.confirm(f"Remove {picked[1]} as a tester on {name}?"):
            self._change("DELETE", f"/owner/testers/{server_id}/{picked[0]}")

    def _tester_item_changed(self, item: QTableWidgetItem) -> None:
        if self._filling or item.column() != 2:
            return
        server_id = self._tester_server.currentData()
        user_id = item.data(Qt.ItemDataRole.UserRole)
        on = item.checkState() == Qt.CheckState.Checked
        if on and not self.confirm(
            "Let this tester use the live overlays, AutoStream and nodes? "
            "They are shared with real broadcasts."
        ):
            self._filling = True
            item.setCheckState(Qt.CheckState.Unchecked)
            self._filling = False
            return
        self._change("PUT", f"/owner/testers/{server_id}/{user_id}", {"shared": on})
