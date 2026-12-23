"""The Nodes sub-tab: friend requests from the nodes, and getting one working again
(contract §11.3)."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QGridLayout,
    QGroupBox,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.hub.claims import ClaimSession
from league_cast_assist.hub.errors import HubError
from league_cast_assist.hub.leaguestream import LeagueStreamClient
from league_cast_assist.ui.autostream_page import ERROR, _plain, node_text
from league_cast_assist.ui.hub_session import HubCall, HubSession

POLL_MS = 10_000
SCOPE = "leaguestream:pov"
MAX_NAMES = 10
RIOT_ID = re.compile(r"[^#]{3,16}#[^#\s]{3,5}")
STATUS = "status"

# Mildest first: what a node is asked to do, its button, and what it costs.
RECOVERY = {
    "agent": ("Restart agent", "The node's helper program restarts. A running game stays open."),
    "client": ("Restart League", "The game on it closes, and League starts again."),
    "reboot": (
        "Reboot node",
        "The game on it closes and Windows restarts. This takes some minutes and is what "
        "helps when Vanguard shows an error.",
    ),
}


def riot_ids(text: str) -> tuple[list[str], str]:
    """The names, one per line, and what is wrong with them."""
    names = list(dict.fromkeys(line.strip() for line in text.splitlines() if line.strip()))
    wrong = [name for name in names if not RIOT_ID.fullmatch(name)]
    if wrong:
        return names, f"Not a Riot ID (Name#TAG): {', '.join(wrong)}"
    if not names:
        return names, "Type at least one Riot ID, such as Name#TAG."
    if len(names) > MAX_NAMES:
        return names, f"At most {MAX_NAMES} players at a time."
    return names, ""


class NodesPage(QWidget):
    """Asks for the nodes only while the tab is on screen."""

    def __init__(
        self,
        hub: HubSession,
        claims: ClaimSession,
        client: LeagueStreamClient | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._hub = hub
        self._claims = claims
        self.client = client or LeagueStreamClient(hub.client, claims)
        self._server: str | None = None
        self._nodes: list[dict[str, Any]] | None = None  # None: not known now
        self._online: set[str] = set()
        self._recovery: dict[str, dict[str, Any] | None] = {}
        self._friends: dict[str, set[str] | None] = {}  # None: the node did not answer
        self._sent: dict[tuple[str, str], str] = {}  # (node, player) -> how the request went
        self._errors: dict[str, str] = {}
        self._calls: dict[str, HubCall] = {}
        self._closing = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll)
        body = QWidget()
        scroll.setWidget(body)
        layout = QVBoxLayout(body)
        self.hint = _plain()
        self.hint.setObjectName("Muted")
        layout.addWidget(self.hint)
        self.error = _plain()
        self.error.setStyleSheet(ERROR)
        layout.addWidget(self.error)

        nodes = QGroupBox("Nodes")
        self._node_grid = QGridLayout(nodes)
        self._node_grid.setColumnStretch(0, 1)
        self.labels: dict[str, QLabel] = {}
        self.buttons: dict[tuple[str, str], QPushButton] = {}
        layout.addWidget(nodes)

        friends = QGroupBox("Friends")
        box = QVBoxLayout(friends)
        box.addWidget(
            _plain(
                "The nodes watch a match through a friend who plays in it. Send the requests "
                "early: each player has to accept them. One player per node is enough."
            )
        )
        self.players = QPlainTextEdit()
        self.players.setPlaceholderText("One Riot ID per line, such as Name#TAG")
        self.players.setMaximumHeight(130)
        self.players.textChanged.connect(self._render_friends)
        box.addWidget(self.players)
        self.send = QPushButton("Send friend requests")
        self.send.clicked.connect(lambda _checked=False: self._send_clicked())
        box.addWidget(self.send)
        self._friend_grid = QGridLayout()
        box.addLayout(self._friend_grid)
        self.cells: dict[tuple[str, str], QLabel] = {}
        self._shown: tuple[list[str], list[str]] = ([], [])
        layout.addWidget(friends)
        layout.addStretch(1)

        self._timer = QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self.refresh)
        self.render_all()

    # ── what is claimed ────────────────────────────────────────────────────
    @property
    def _permitted(self) -> bool:
        user = self._hub.client.user
        return user is not None and SCOPE in user.scopes

    @property
    def held(self) -> list[str]:
        prefix = "pov-node:"
        return [r.removeprefix(prefix) for r in self._claims.resources if r.startswith(prefix)]

    @property
    def workers(self) -> list[HubCall]:
        """Calls in progress; the window waits for them at close."""
        return list(self._calls.values())

    def confirm(self, text: str) -> bool:
        answer = QMessageBox.question(self, "Nodes", text)
        return answer == QMessageBox.StandardButton.Yes

    # ── when to ask ────────────────────────────────────────────────────────
    def showEvent(self, event) -> None:  # noqa: ANN001, N802
        super().showEvent(event)
        self._timer.start()
        self.refresh()

    def hideEvent(self, event) -> None:  # noqa: ANN001, N802
        super().hideEvent(event)
        self._timer.stop()

    def shutdown(self) -> None:
        """The window is closing: start nothing more."""
        self._closing = True
        self._timer.stop()

    def on_hub_changed(self) -> None:
        user = self._hub.client.user
        server = f"{user.id}/{user.server}" if user is not None else None
        if server != self._server:
            self._server = server
            self._nodes, self._errors, self._sent = None, {}, {}
            if self.isVisible():
                self.refresh()
        self.render_all()

    # ── calls ──────────────────────────────────────────────────────────────
    def refresh(self) -> None:
        def ask() -> tuple[Any, ...]:
            state = self.client.state()
            nodes = [n for n in state["nodes"] if n.get("role") == "pov" and n.get("enabled")]
            recovery, friends = {}, {}
            for name in (str(n["name"]) for n in nodes):
                try:
                    recovery[name] = self.client.recovery(name)
                except HubError:
                    recovery[name] = None
                try:
                    friends[name] = {friend.casefold() for friend in self.client.friends(name)}
                except HubError:
                    friends[name] = None  # its own row says so; the others still show
            paths = (state.get("restream") or {}).get("paths") or []
            online = {str(p.get("name")) for p in paths if p.get("online")}
            return nodes, online, recovery, friends

        def done(reply: tuple[Any, ...]) -> None:
            self._nodes, self._online, self._recovery, self._friends = reply

        self._call(STATUS, ask, done)

    def _call(self, key: str, call: Callable[[], Any], done: Callable[[Any], object]) -> None:
        if key in self._calls or self._server is None or self._closing:
            return
        server = self._server
        reply: list[Any] = []
        refused: list[str] = []

        def run() -> None:
            try:
                reply.append(call())
            except HubError as exc:
                refused.append(exc.detail)
                if key != STATUS:  # asked again and again; the page shows it
                    raise

        worker = HubCall(run)

        def finished() -> None:
            worker.wait()  # `finished` comes just before the thread really ends
            del self._calls[key]
            worker.deleteLater()
            if server == self._server:
                self._errors[key] = refused[0] if refused else worker.error
                if reply:
                    done(reply[0])
                elif key == STATUS:
                    self._nodes = None
            self.render_all()
            if self.isVisible() and (key != STATUS or server != self._server):
                self.refresh()

        self._calls[key] = worker
        self._errors[key] = "" if key != STATUS else self._errors.get(key, "")
        worker.finished.connect(finished)
        worker.start()
        self.render_all()

    # ── actions ────────────────────────────────────────────────────────────
    def _recover_clicked(self, node: str, action: str) -> None:
        title, cost = RECOVERY[action]
        if action == "agent" or self.confirm(f"{title}: {node}?\n\n{cost}"):
            body = {"node": node, "action": action}

            def done(reply: dict[str, Any]) -> None:
                self._recovery[node] = reply.get("recovery")

            self._call(f"node {node}", lambda: self.client.control("node_recover", body), done)

    def _send_clicked(self) -> None:
        names, wrong = riot_ids(self.players.toPlainText())
        self._errors["names"] = wrong
        self.render_all()
        if wrong:
            return
        for node in self.held:
            # A node is not asked again for players who are its friends already.
            friends = self._friends.get(node) or set()
            missing = [name for name in names if name.casefold() not in friends]
            if missing:
                self._request_friends(node, missing)

    def _request_friends(self, node: str, names: list[str]) -> None:
        def done(reply: dict[str, Any]) -> None:
            for result in reply.get("results") or []:
                text = "requested" if result.get("ok") else str(result.get("error") or "refused")
                self._sent[(node, str(result.get("name")).casefold())] = text

        body = {"node": node, "names": names}
        self._call(f"friends {node}", lambda: self.client.control("friends_request", body), done)

    # ── drawing ────────────────────────────────────────────────────────────
    def render_all(self) -> None:
        held = self.held
        if not self._permitted:
            self.hint.setText(
                "Only people with the three-lane view permission can use the nodes. "
                "An admin gives it on the Admin tab."
            )
        else:
            self.hint.setText("Claim a node on the Claim tab to use it.")
        self.hint.setVisible(not (self._permitted and held))
        text = "\n".join(dict.fromkeys(e for e in self._errors.values() if e))
        self.error.setText(text)
        self.error.setVisible(bool(text))
        self._render_nodes(held)
        sending = any(key.startswith("friends ") for key in self._calls)
        self.send.setEnabled(self._permitted and bool(held) and not sending)
        self.send.setText("Sending…" if sending else "Send friend requests")
        self._render_friends()

    def _render_nodes(self, held: list[str]) -> None:
        nodes = {str(n["name"]): n for n in self._nodes or []}
        names = sorted({*nodes, *held})  # a claimed node stays in reach when nothing answers
        if names != list(self.labels):
            _clear(self._node_grid)
            self.labels, self.buttons = {}, {}
            for row, name in enumerate(names):
                self.labels[name] = _plain()
                self._node_grid.addWidget(self.labels[name], row, 0)
                for column, (action, (title, cost)) in enumerate(RECOVERY.items(), 1):
                    button = self.buttons[(name, action)] = QPushButton(title)
                    button.setToolTip(cost)
                    button.clicked.connect(
                        lambda _checked=False, name=name, action=action: self._recover_clicked(
                            name, action
                        )
                    )
                    self._node_grid.addWidget(button, row, column)
        for name, label in self.labels.items():
            text = node_text(nodes[name], self._online) if name in nodes else f"{name}: unknown"
            recovery = self._recovery.get(name) or {}
            if recovery:
                title = RECOVERY.get(str(recovery.get("action")), ("Recovery",))[0]
                text += f"\n{title}: {recovery.get('message')}"
            label.setText(text)
            busy = recovery.get("phase") == "running" or f"node {name}" in self._calls
            for action in RECOVERY:
                self.buttons[(name, action)].setEnabled(
                    self._permitted and name in held and not busy
                )

    def _render_friends(self) -> None:
        players = riot_ids(self.players.toPlainText())[0][:MAX_NAMES]
        nodes = [str(n["name"]) for n in self._nodes or []]
        if (nodes, players) != self._shown:
            self._shown = (nodes, players)
            _clear(self._friend_grid)
            self.cells = {}
            if players:
                for column, node in enumerate(nodes, 1):
                    self._friend_grid.addWidget(_plain(node), 0, column)
                for row, player in enumerate(players, 1):
                    self._friend_grid.addWidget(_plain(player), row, 0)
                    for column, node in enumerate(nodes, 1):
                        cell = self.cells[(node, player)] = _plain()
                        self._friend_grid.addWidget(cell, row, column)
        for (node, player), cell in self.cells.items():
            friends, name = self._friends.get(node), player.casefold()
            if friends is not None and name in friends:
                text = "friend"
            else:
                text = self._sent.get((node, name)) or (
                    "League does not answer" if friends is None else "not a friend"
                )
            cell.setText(text)


def _clear(grid: QGridLayout) -> None:
    while grid.count():
        widget = grid.takeAt(0).widget()
        widget.hide()
        widget.deleteLater()
