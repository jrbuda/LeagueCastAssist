"""The AutoStream sub-tab: start, steer and stop an autostream (contract §11.3)."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.hub.claims import ClaimSession
from league_cast_assist.hub.errors import HubError
from league_cast_assist.hub.leaguestream import LeagueStreamClient
from league_cast_assist.ui.hints import TODO, muted
from league_cast_assist.ui.hub_session import HubCall, HubSession

POLL_MS = 5000
SCOPE = "leaguestream:solo"
CODE = re.compile(r"[A-Za-z0-9-]{6,64}")
MAX_TITLE = 140
MAX_NAME = 40
AUTO = "auto"
SCENES_PER_ROW = 5

ERROR = "color:#ff8a8a;"
SHOWN = "background:#1d7a3a;color:white;font-weight:bold;"

STATUS, ACTION = "status", "action"


def _plain(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


def error_text(error: HubError) -> str:
    if error.code == "service_busy":
        return f"AutoStream is busy: {error.detail}"
    return error.detail


def node_text(node: dict[str, Any], online_paths: set[str]) -> str:
    """``online_paths`` is what the media server receives, whatever the node believes."""
    name = node.get("name")
    if node.get("stale"):
        return f"{name}: offline"
    parts = ["online", "in game" if (node.get("game") or {}).get("running") else "not in a game"]
    sending = online_paths.intersection(node.get("publish_paths") or [])
    parts.append("sending its picture" if sending else "not sending")
    return f"{name}: {', '.join(parts)}"


def session_text(session: dict[str, Any], stream: dict[str, Any]) -> str:
    state = str(session.get("state"))
    if session.get("active"):
        live = "LIVE on Twitch" if stream.get("live") else "not live on Twitch"
        step = str(session.get("step") or state).replace("_", " ")
        doing = "" if step == "live" else f", {step}"
        scene = session.get("scene") or {}
        by_hand = " (chosen by hand)" if scene.get("by_hand") else ""
        text = (
            f"{session.get('channel')}: {live}. Game {session.get('map')} of "
            f"{session.get('maps')}{doing}. Scene: {scene.get('current')}{by_hand}."
        )
        if stream.get("restarts"):
            text += f" OBS was restarted {stream['restarts']} times."
    else:
        text = f"{session.get('channel')}: {state}"
    text += f"\nNode: {session.get('node')}"
    if session.get("code"):  # only for whoever may start one
        text += f", tournament code {session['code']}"
    if session.get("last_error"):
        text += f"\nLast error: {session['last_error']}"
    return text


class _Picker(QComboBox):
    """Scrolling the page must not change a choice, so the wheel is left to the page."""

    def wheelEvent(self, event) -> None:  # noqa: ANN001, N802
        event.ignore()


class _Number(QSpinBox):
    def wheelEvent(self, event) -> None:  # noqa: ANN001, N802
        event.ignore()


class TeamsBox(QGroupBox):
    """Follows the running autostream until something is typed, and again once it is sent."""

    def __init__(self, send: Callable[[dict[str, Any]], object]) -> None:
        super().__init__("Teams")
        self._loading = False
        self._logos: list[str] | None = None
        self.edited = False

        layout = QVBoxLayout(self)
        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        self.names: dict[str, QLineEdit] = {}
        self.logos: dict[str, QComboBox] = {}
        self.scores: dict[str, QSpinBox] = {}
        for row, side in enumerate(("blue", "red")):
            name = self.names[side] = QLineEdit()
            name.setMaxLength(MAX_NAME)
            name.setPlaceholderText(f"{side.capitalize()} team")
            logo = self.logos[side] = _Picker()
            logo.setMinimumContentsLength(16)
            score = self.scores[side] = _Number()
            score.setRange(0, 3)
            grid.addWidget(QLabel(side.capitalize()), row, 0)
            grid.addWidget(name, row, 1)
            grid.addWidget(logo, row, 2)
            grid.addWidget(QLabel("Score"), row, 3)
            grid.addWidget(score, row, 4)
            name.textChanged.connect(self._on_edited)
            logo.currentIndexChanged.connect(self._on_edited)
            score.valueChanged.connect(self._on_edited)
        layout.addLayout(grid)

        buttons = QHBoxLayout()
        self.best_of = _Picker()
        for games in (1, 3, 5):
            self.best_of.addItem(f"Best of {games}", games)
        self.best_of.setCurrentIndex(1)
        self.best_of.currentIndexChanged.connect(self._on_edited)
        self.swap = QPushButton("Swap sides")
        self.swap.clicked.connect(lambda _checked=False: self._swap())
        self.send = QPushButton("Show teams")
        self.send.setToolTip("Puts these names, logos and scores on the stream")
        self.swap.setToolTip("Swaps blue and red here. Press Show teams to put it on the stream.")
        self.send.clicked.connect(lambda _checked=False: send(self.value()))
        for widget in (self.best_of, self.swap, self.send):
            buttons.addWidget(widget)
        buttons.addStretch(1)
        layout.addLayout(buttons)

    def _on_edited(self) -> None:
        if not self._loading:
            self.edited = True

    def _team(self, side: str) -> dict[str, Any]:
        return {
            "name": self.names[side].text().strip(),
            "logo": self.logos[side].currentData(),
            "score": self.scores[side].value(),
        }

    def value(self) -> dict[str, Any]:
        for score in self.scores.values():
            score.interpretText()
        return {
            "best_of": self.best_of.currentData(),
            "blue": self._team("blue"),
            "red": self._team("red"),
        }

    def _swap(self) -> None:
        """Only in the form; "Show teams" puts it on the stream."""
        blue, red = self._team("blue"), self._team("red")
        self._fill("blue", red)
        self._fill("red", blue)
        self.edited = True

    def _fill(self, side: str, team: dict[str, Any]) -> None:
        self.names[side].setText(str(team.get("name") or ""))
        self.logos[side].setCurrentIndex(max(0, self.logos[side].findData(team.get("logo"))))
        self.scores[side].setValue(int(team.get("score") or 0))

    def load(self, teams: dict[str, Any] | None, logos: list[str]) -> None:
        """What the autostream shows now. Never touches what is being typed."""
        self._loading = True
        if logos != self._logos:
            self._logos = list(logos)
            for combo in self.logos.values():
                chosen = combo.currentData()
                combo.clear()
                combo.addItem("No logo", None)
                for logo in logos:
                    combo.addItem(logo.replace("_", " "), logo)
                combo.setCurrentIndex(max(0, combo.findData(chosen)))
        if not self.edited:
            teams = teams or {}
            self.best_of.setCurrentIndex(self.best_of.findData(teams.get("best_of") or 3))
            for side in ("blue", "red"):
                self._fill(side, teams.get(side) or {})
        self._loading = False


class AutoStreamPage(QWidget):
    """Asks for the status only while the tab is on screen."""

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
        self._state: dict[str, Any] | None = None  # None: not known now
        self._streams: dict[str, dict[str, Any]] = {}  # channel -> what its OBS sends
        self._shown_session: object = None  # whose teams the form holds
        self._closing = False
        self._acted = 0  # actions finished, to tell a status from before one
        self._calls: dict[str, HubCall] = {}
        self._errors: dict[str, str] = {}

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
                "A node joins the match as a spectator and streams it to Twitch by itself, "
                "with its own scenes. Your own OBS is not needed."
            )
        )
        self.hint = _plain()
        self.hint.setStyleSheet(TODO)
        layout.addWidget(self.hint)
        self.error = _plain()
        self.error.setStyleSheet(ERROR)
        layout.addWidget(self.error)

        layout.addWidget(self._build_status())
        self.start_box = self._build_start()
        layout.addWidget(self.start_box)
        self.control_box = self._build_control()
        layout.addWidget(self.control_box)
        self.teams = TeamsBox(self._send_teams)
        layout.addWidget(self.teams)
        layout.addStretch(1)

        self._timer = QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self.refresh)
        self.render_all()

    # ── layout ─────────────────────────────────────────────────────────────
    def _build_status(self) -> QGroupBox:
        box = QGroupBox("Status")
        form = QFormLayout(box)
        self.streams, self.nodes, self.paths = _plain(), _plain(), _plain()
        form.addRow("Running now", self.streams)
        form.addRow("Nodes", self.nodes)
        form.addRow("Incoming video", self.paths)
        return box

    def _build_start(self) -> QGroupBox:
        box = QGroupBox("Start an autostream")
        form = QFormLayout(box)
        self.channel = _plain()
        self.code = QLineEdit()
        self.code.setPlaceholderText("The code the players use to join the lobby")
        self.node = _Picker()
        self.node.setMinimumContentsLength(16)
        self.maps = _Number()
        self.maps.setRange(1, 9)
        self.title = QLineEdit()
        self.title.setMaxLength(MAX_TITLE)
        self.title.setPlaceholderText("Optional")
        form.addRow("Twitch channel", self.channel)
        form.addRow("Tournament code", self.code)
        form.addRow("Node", self.node)
        self.maps.setToolTip(
            "How many games to stream. After the last one the stream ends by itself."
        )
        self.node.setToolTip("The PC that watches the match. Your claim decides the choice.")
        form.addRow("Games to stream", self.maps)
        form.addRow("Stream title", self.title)
        self.start = QPushButton("Start autostream")
        self.start.clicked.connect(lambda _checked=False: self._start_clicked())
        form.addRow("", self.start)
        form.addRow("", muted("This goes live on Twitch right away, with the Starting scene."))
        return box

    def _build_control(self) -> QGroupBox:
        box = QGroupBox("Scenes")
        layout = QVBoxLayout(box)
        layout.addWidget(
            muted(
                "The scenes change by themselves. Press one to show it by hand, and Auto to "
                "let them change by themselves again."
            )
        )
        self._scene_grid = QGridLayout()
        layout.addLayout(self._scene_grid)
        self.scenes: dict[str, QPushButton] = {}
        row = QHBoxLayout()
        self.stop = QPushButton("Stop autostream")
        self.stop.clicked.connect(lambda _checked=False: self._stop_clicked())
        row.addWidget(self.stop)
        row.addStretch(1)
        layout.addLayout(row)
        return box

    # ── what is claimed ────────────────────────────────────────────────────
    @property
    def _channel_name(self) -> str | None:
        """The claim's channel, if the claim holds its autostream."""
        claim = self._claims.claim
        channel = str(claim["channel"]) if claim else ""
        return channel if channel and self._claims.holds(f"autostream:{channel}") else None

    @property
    def _permitted(self) -> bool:
        user = self._hub.client.user
        return user is not None and SCOPE in user.scopes

    @property
    def _session(self) -> dict[str, Any] | None:
        """The autostream running on the claimed channel."""
        channel = (self._channel_name or "").lower()
        for session in (self._state or {}).get("solo") or []:
            if session.get("active") and str(session.get("channel")).lower() == channel:
                return session
        return None

    @property
    def workers(self) -> list[HubCall]:
        """Calls in progress; the window waits for them at close."""
        return list(self._calls.values())

    def confirm(self, text: str) -> bool:
        answer = QMessageBox.question(self, "AutoStream", text)
        return answer == QMessageBox.StandardButton.Yes

    def confirm_live(self, channel: str) -> bool:
        """Replaced in tests."""
        box = QMessageBox(self)
        box.setWindowTitle("AutoStream")
        box.setText(
            f"Go live on twitch.tv/{channel} now?\n\nViewers see the Starting scene right away."
        )
        go = box.addButton("Go live", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        return box.clickedButton() is go

    # ── when to ask ────────────────────────────────────────────────────────
    def showEvent(self, event) -> None:  # noqa: ANN001, N802
        super().showEvent(event)
        self._state = None  # what was on screen last time is old
        self.render_all()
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
            self._state, self._errors = None, {}
            if self.isVisible():
                self.refresh()
        self.render_all()  # the scopes may have changed too

    # ── calls ──────────────────────────────────────────────────────────────
    def refresh(self) -> None:
        def ask() -> tuple[dict[str, Any], list[dict[str, Any]]]:
            return self.client.state(), self.client.solo()["sessions"]

        self._call(STATUS, ask, self._on_status)

    def _control(
        self,
        action: str,
        body: dict[str, Any],
        done: Callable[[Any], object] = lambda _reply: None,
    ) -> None:
        channel = self._channel_name
        if channel is not None:
            body = {"channel": channel, **body}
            self._call(ACTION, lambda: self.client.control(action, body), done)

    def _call(self, key: str, call: Callable[[], Any], done: Callable[[Any], object]) -> None:
        if key in self._calls or self._server is None or self._closing:
            return
        server, acted = self._server, self._acted
        reply: list[Any] = []
        refused: list[str] = []

        def run() -> None:
            try:
                reply.append(call())
            except HubError as exc:
                refused.append(error_text(exc))
                if key != STATUS:  # every 5 s; the page shows it, the log need not
                    raise

        worker = HubCall(run)

        def finished() -> None:
            worker.wait()  # `finished` comes just before the thread really ends
            del self._calls[key]
            worker.deleteLater()
            if server != self._server or (key == STATUS and acted != self._acted):
                # About the previous server, or from before an action finished.
                self.render_all()
                if self.isVisible():
                    self.refresh()
                return
            self._errors[key] = refused[0] if refused else worker.error
            if key == STATUS and not reply:
                self._state = None
            if key == ACTION:
                self._acted += 1
            if reply:
                done(reply[0])
            self.render_all()
            if key == ACTION and self.isVisible():
                self.refresh()  # show what the action did, not five seconds later

        self._calls[key] = worker
        worker.finished.connect(finished)
        worker.start()
        if key == ACTION:
            self._errors[ACTION] = ""
            self.render_all()

    def _on_status(self, reply: tuple[dict[str, Any], list[dict[str, Any]]]) -> None:
        self._state, sessions = reply
        self._streams = {str(s.get("channel")): s.get("stream") or {} for s in sessions}

    # ── actions ────────────────────────────────────────────────────────────
    def _start_clicked(self) -> None:
        code, title = self.code.text().strip(), self.title.text().strip()
        if not CODE.fullmatch(code):
            self._errors[ACTION] = (
                "A tournament code has 6 to 64 characters: letters, digits and hyphens."
            )
            self.render_all()
            return
        self.maps.interpretText()
        body = {"code": code, "node": self.node.currentText(), "maps": self.maps.value()}
        if title:
            body["title"] = title
        if self.confirm_live(self._channel_name or ""):
            self._control("solo_start", body)

    def _stop_clicked(self) -> None:
        if self.confirm(f"Stop the autostream on {self._channel_name}? Its Twitch stream ends."):
            self._control("solo_stop", {})

    def _send_teams(self, teams: dict[str, Any]) -> None:
        def done(_reply: Any) -> None:
            if self.teams.value() == teams:  # else more was typed meanwhile
                self.teams.edited = False

        self._control("solo_teams", teams, done)

    # ── drawing ────────────────────────────────────────────────────────────
    def render_all(self) -> None:
        channel, permitted, session = self._channel_name, self._permitted, self._session
        allowed = permitted and channel is not None
        idle = ACTION not in self._calls

        if not permitted:
            self.hint.setText(
                "Only people with the AutoStream permission can start one. "
                "An admin gives it on the Admin tab."
            )
        else:
            self.hint.setText(
                "To use this, tick AutoStream on the Claim tab first. "
                "A node is picked for you."
            )
        no_node = allowed and not any(
            r.startswith("pov-node:") for r in self._claims.resources
        )
        if no_node:
            self.hint.setText("To start, tick a node on the Claim tab and press Save changes.")
        self.hint.setVisible(not allowed or no_node)
        text = "\n".join(dict.fromkeys(e for e in self._errors.values() if e))
        self.error.setText(text)
        self.error.setVisible(bool(text))
        self._render_status()

        # With an unknown state nothing is ruled out: Stop must stay in reach.
        running = session is not None
        known = self._state is not None
        self.start_box.setVisible(permitted and not running)
        self.channel.setText(channel or "None claimed")
        self._render_nodes()
        self.start.setEnabled(allowed and idle and known and self.node.count() > 0)

        self.control_box.setVisible(permitted and (running or not known))
        self.stop.setEnabled(allowed and idle)
        scene = (session or {}).get("scene") or {}
        self._render_scenes(scene, allowed and idle)

        self.teams.setVisible(permitted and running)
        self.teams.send.setEnabled(allowed and idle)
        if session is not None:
            if session.get("id") != self._shown_session:
                self._shown_session = session.get("id")
                self.teams.edited = False
            self.teams.load(session.get("teams"), scene.get("logos") or [])

    def _render_status(self) -> None:
        if self._state is None:
            for label in (self.streams, self.nodes, self.paths):
                label.setText("Unknown")
            return
        restream = self._state.get("restream") or {}
        paths = restream.get("paths") or []
        online = {str(p.get("name")) for p in paths if p.get("online")}
        self.streams.setText(
            "\n".join(
                session_text(s, self._streams.get(str(s.get("channel"))) or {})
                for s in self._state["solo"]
            )
            or "None"
        )
        self.nodes.setText(
            "\n".join(
                node_text(n, online)
                for n in self._state["nodes"]
                if n.get("role") == "pov" and n.get("enabled")
            )
            or "None"
        )
        if restream.get("error"):
            self.paths.setText(f"Not answering: {restream['error']}")
        else:
            self.paths.setText(
                "\n".join(
                    f"{p.get('name')}: {'receiving' if p.get('online') else 'nothing arriving'}"
                    for p in paths
                )
                or "Receiving nothing"
            )

    def _render_nodes(self) -> None:
        prefix = "pov-node:"
        held = [r.removeprefix(prefix) for r in self._claims.resources if r.startswith(prefix)]
        if held != [self.node.itemText(i) for i in range(self.node.count())]:
            chosen = self.node.currentText()
            self.node.clear()
            self.node.addItems(held)
            self.node.setCurrentIndex(max(0, self.node.findText(chosen)) if held else -1)

    def _render_scenes(self, scene: dict[str, Any], enabled: bool) -> None:
        names = [AUTO, *(str(n) for n in scene["scenes"])] if scene.get("scenes") else []
        if names != list(self.scenes):
            for button in self.scenes.values():
                button.hide()
                button.deleteLater()
            self.scenes = {}
            for index, name in enumerate(names):
                button = QPushButton("Auto" if name == AUTO else name)
                button.clicked.connect(
                    lambda _checked=False, name=name: self._control("solo_scene", {"scene": name})
                )
                self._scene_grid.addWidget(button, *divmod(index, SCENES_PER_ROW))
                self.scenes[name] = button
        for name, button in self.scenes.items():
            on = not scene.get("by_hand") if name == AUTO else name == scene.get("current")
            button.setStyleSheet(SHOWN if on else "")
            button.setEnabled(enabled)
