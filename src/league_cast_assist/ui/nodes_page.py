"""The Nodes sub-tab: how the nodes are, and getting one working again (contract §11.3)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QGridLayout,
    QGroupBox,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.hub.claims import ClaimSession
from league_cast_assist.hub.errors import HubError
from league_cast_assist.hub.leaguestream import LeagueStreamClient
from league_cast_assist.ui.autostream_page import ERROR, _plain, node_text
from league_cast_assist.ui.hints import TODO, muted
from league_cast_assist.ui.hub_session import HubCall, HubSession
from league_cast_assist.ui.threeview_page import _clear

POLL_MS = 10_000
SCOPE = "leaguestream:pov"
STATUS = "status"

# Mildest first: what a node is asked to do, its button, and what it costs.
RECOVERY = {
    "agent": ("Restart helper", "The node's helper program restarts. A running game stays open."),
    "client": ("Restart League", "The game on it closes, and League starts again."),
    "reboot": (
        "Reboot node",
        "The game on it closes and Windows restarts. This takes some minutes and is what "
        "helps when Vanguard shows an error.",
    ),
}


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
        layout.addWidget(
            muted(
                "Nodes are the PCs that watch the match for AutoStream and the three-lane view. "
                "When one acts up, try its buttons from left to right."
            )
        )
        self.hint = _plain()
        self.hint.setStyleSheet(TODO)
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
            self._nodes, self._errors = None, {}
            if self.isVisible():
                self.refresh()
        self.render_all()

    # ── calls ──────────────────────────────────────────────────────────────
    def refresh(self) -> None:
        def ask() -> tuple[Any, ...]:
            state = self.client.state()
            nodes = [n for n in state["nodes"] if n.get("role") == "pov" and n.get("enabled")]
            recovery = {}
            for name in (str(n["name"]) for n in nodes):
                try:
                    recovery[name] = self.client.recovery(name)
                except HubError:
                    recovery[name] = None
            paths = (state.get("restream") or {}).get("paths") or []
            online = {str(p.get("name")) for p in paths if p.get("online")}
            return nodes, online, recovery

        def done(reply: tuple[Any, ...]) -> None:
            self._nodes, self._online, self._recovery = reply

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

    # ── drawing ────────────────────────────────────────────────────────────
    def render_all(self) -> None:
        held = self.held
        if not self._permitted:
            self.hint.setText(
                "Only people with the three-lane view permission can use the nodes. "
                "An admin gives it on the Admin tab."
            )
        else:
            self.hint.setText("To use the buttons, tick the node on the Claim tab first.")
        self.hint.setVisible(not (self._permitted and held))
        text = "\n".join(dict.fromkeys(e for e in self._errors.values() if e))
        self.error.setText(text)
        self.error.setVisible(bool(text))
        self._render_nodes(held)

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
