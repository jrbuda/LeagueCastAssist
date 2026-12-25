"""The Three-lane view sub-tab: three nodes in the producer's game, and their pictures as
one feed for OBS (contract §11.3). It works from top to bottom."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QEvent, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QDoubleSpinBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.config import AppSettings
from league_cast_assist.hub.claims import ClaimSession
from league_cast_assist.hub.clock_sync import DRIFT, clock_report
from league_cast_assist.hub.errors import HubError
from league_cast_assist.hub.leaguestream import LeagueStreamClient
from league_cast_assist.models import MatchState
from league_cast_assist.threeview.server import Feed, FeedServer, page_address
from league_cast_assist.ui.autostream_page import ERROR, _Picker, _plain
from league_cast_assist.ui.hints import TODO, muted
from league_cast_assist.ui.hub_session import HubCall, HubSession
from league_cast_assist.ui.obs_help_dialog import ObsHelpDialog
from league_cast_assist.ui.power import and_list

SCOPE = "leaguestream:pov"
RESOURCE = "threeview"
NODES = 3
STATUS_MS, FRIENDS_MS, CLOCK_MS = 5000, 10_000, 5000
MAX_NAMES = 10
MAX_TRIM = 10.0
RIOT_ID = re.compile(r"[^#]{3,16}#[^#\s]{3,5}")
ROLES = ("TOP", "MIDDLE", "BOTTOM")  # lanes 1, 2 and 3, from left to right
ROLE_NAMES = {
    "TOP": "Top", "JUNGLE": "Jungle", "MIDDLE": "Mid", "BOTTOM": "ADC", "UTILITY": "Support",
}  # fmt: skip

BLOCKED = (
    "The video does not reach OBS on this PC: the network or a firewall blocks it. "
    "It comes from media.budaslounge.com, UDP port 8189."
)
STATUS, FRIENDS, CLOCK, ACTION = "status", "friends", "clock", "action"
QUIET = (STATUS, FRIENDS, CLOCK)  # again and again; the page shows it, the log need not


class _Trim(QDoubleSpinBox):
    def wheelEvent(self, event) -> None:  # noqa: ANN001, N802
        event.ignore()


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


def phase_text(node: dict[str, Any]) -> str:
    phase = str(node.get("phase"))
    if phase == "failed":
        return f"failed: {node.get('error')}"
    through = f", through {node['friend']}" if node.get("friend") else ""
    return {
        "waiting_for_friend": "waiting for a listed player to be in a game",
        "spectating": "opening the game" + through,
        "attached": "in the game" + through,
    }.get(phase, phase.replace("_", " "))


def lane_text(lane: dict[str, Any]) -> str:
    offset, sync = lane.get("offset"), lane.get("sync")
    if offset is None:
        text = "starting" if sync == "starting" else "offset unknown"
    elif sync == "synced":
        text = f"in time ({offset:+.1f} s)"
    else:
        text = f"{abs(offset):.1f} s {'ahead' if offset > 0 else 'behind'}"
    if not lane.get("receiving"):
        text += ", no picture"
    if lane.get("error"):
        text += f", {lane['error']}"
    return f"{lane.get('node')}: {text}"


def sync_text(view: dict[str, Any], sending: bool, playing: bool = False) -> str:
    """What the producer has to know or do, or nothing while all is well."""
    if view.get("clock") == "wrong_game":
        return (
            "The nodes are in a different match. Open the same match on this PC, or press Leave "
            "and join again."
        )
    if view.get("clock") == "no_clock":
        if sending:
            return "Waiting for your game clock to arrive."
        return "LCA cannot read your game clock. Open the match on this PC to sync."
    lines = []
    lanes = view.get("lanes") or []
    behind = [float(lane["behind"]) for lane in lanes if lane.get("sync") == "behind"]
    if behind:
        if playing and len(behind) == len(lanes) and max(behind) - min(behind) <= DRIFT:
            return (
                "All good: the three screens are in step with each other. You are playing this "
                f"match yourself, and spectators see it {max(behind):.0f} s later."
            )
        most = f"{max(behind):g} s"
        lines.append(
            f"The nodes are {most} behind you. Hold your own view back by {most} to match."
        )
    if any(lane.get("sync") == "off" and abs(lane["offset"]) > DRIFT for lane in lanes):
        lines.append("Out of sync, press Sync now")
    return "\n".join(lines)


class ThreeViewPage(QWidget):
    """Asks only while the tab is on screen. The clock goes out as long as it is claimed."""

    def __init__(
        self,
        hub: HubSession,
        claims: ClaimSession,
        client: LeagueStreamClient | None = None,
        settings: Callable[[], AppSettings] | None = None,
        save: Callable[[], object] = lambda: None,
        parent: QWidget | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(parent)
        self._hub = hub
        self._claims = claims
        self.client = client or LeagueStreamClient(hub.client, claims)
        own = AppSettings()
        self._settings = settings or (lambda: own)
        self._save = save
        self._now = clock
        self.feed_server = FeedServer(Feed(self.client.feed))
        self._server: str | None = None
        self._state: dict[str, Any] | None = None  # None: not known now
        self._match = MatchState()  # what runs on this PC
        self._friends: dict[str, set[str] | None] = {}  # None: the node did not answer
        self._missed: set[str] = set()  # nodes whose last answer is missing
        self._sent: dict[tuple[str, str], str] = {}  # (node, player) -> how the request went
        self._side = "blue"
        self._chosen: list[str | None] = [None] * NODES
        self._half_chosen = False  # a running view's new side still lacks a player
        self._game: Any = None  # the game that the choice above is for
        self._errors: dict[str, str] = {}
        self._calls: dict[str, HubCall] = {}
        self._acted = 0  # an answer from before an action finished is old
        self._closing = False
        self._leading = False  # just claimed: scroll to the next step once it is known

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        outer.addWidget(self._scroll)
        body = QWidget()
        self._scroll.setWidget(body)
        self._layout = QVBoxLayout(body)
        self._layout.addWidget(
            muted(
                "Shows three players' screens side by side in your OBS. "
                "Work from top to bottom."
            )
        )
        self.hint = _plain()
        self.hint.setStyleSheet(TODO)
        self._layout.addWidget(self.hint)
        self.error = _plain()
        self.error.setStyleSheet(ERROR)
        self._layout.addWidget(self.error)
        self._build_players()
        self._build_friends()
        self._build_attach()
        self._build_lanes()
        self._build_view()
        self._build_obs()
        replays = _plain("Instant replays: coming later")
        replays.setEnabled(False)
        self._layout.addWidget(replays)
        self._layout.addStretch(1)

        self._timers = []
        for every, ask in ((STATUS_MS, self.refresh), (FRIENDS_MS, self.refresh_friends)):
            timer = QTimer(self)
            timer.setInterval(every)
            timer.timeout.connect(ask)
            self._timers.append(timer)
        self._clock_timer = QTimer(self)
        self._clock_timer.setInterval(CLOCK_MS)
        self._clock_timer.timeout.connect(self.send_clock)
        self.render_all()

    # ── layout ─────────────────────────────────────────────────────────────
    def _group(self, title: str) -> tuple[QGroupBox, QVBoxLayout]:
        box = QGroupBox(title)
        self._layout.addWidget(box)
        return box, QVBoxLayout(box)

    def _button(self, text: str, clicked: Callable[[], object]) -> QPushButton:
        button = QPushButton(text)
        button.clicked.connect(lambda _checked=False: clicked())
        return button

    def _build_players(self) -> None:
        self.players_box, layout = self._group("1. Players")
        layout.addWidget(
            _plain(
                "A node can only watch a match when a friend of its League account plays in it. "
                "List players of the match: one is enough, but more is safer."
            )
        )
        self.players = QPlainTextEdit()
        self.players.setPlaceholderText("One Riot ID per line, such as Name#TAG")
        self.players.setMaximumHeight(130)
        self.players.setPlainText("\n".join(self._settings().threeview.players))
        self.players.textChanged.connect(self.render_all)
        self.players.installEventFilter(self)  # saves the list when the box is left
        layout.addWidget(self.players)
        self.wrong = _plain()
        self.wrong.setObjectName("Muted")
        layout.addWidget(self.wrong)
        self.fill = self._button("Fill from game", self._fill_clicked)
        self.fill.setToolTip("Takes the players from the match that is open on this PC")
        layout.addWidget(self.fill)

    def _build_friends(self) -> None:
        self.friends_box, layout = self._group("2. Friends")
        layout.addWidget(
            _plain(
                "Each player has to accept in the League client, so send these well before "
                "the match."
            )
        )
        self.send = self._button("Send friend requests", self._send_clicked)
        layout.addWidget(self.send)
        self._friend_grid = QGridLayout()
        layout.addLayout(self._friend_grid)
        self.cells: dict[tuple[str, str], QLabel] = {}
        self._shown: tuple[list[str], list[str]] = ([], [])

    def _build_attach(self) -> None:
        self.attach_box, layout = self._group("3. Join the match")
        layout.addWidget(_plain("Once the match has started, the nodes open it as spectators."))
        self.attach_hint = _plain()
        self.attach_hint.setObjectName("Muted")
        layout.addWidget(self.attach_hint)
        self._node_grid = QGridLayout()
        self._node_grid.setColumnStretch(0, 1)
        layout.addLayout(self._node_grid)
        self.node_labels: dict[str, QLabel] = {}
        self.retry: dict[str, QPushButton] = {}
        row = QHBoxLayout()
        self.attach = self._button("Join the match", self._attach_clicked)
        self.detach = self._button("Leave", self._detach_clicked)
        row.addWidget(self.attach)
        row.addWidget(self.detach)
        row.addStretch(1)
        layout.addLayout(row)

    def _build_lanes(self) -> None:
        self.lanes_box, layout = self._group("4. Choose the players")
        layout.addWidget(_plain("Whose screen is on the left, in the middle and on the right."))
        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        self.side = _Picker()
        for side in ("blue", "red"):
            self.side.addItem(f"{side.capitalize()} side", side)
        # `activated` is a person's choice only, never one that the page shows itself.
        self.side.activated.connect(lambda _index: self._side_picked())
        grid.addWidget(QLabel("Side"), 0, 0)
        grid.addWidget(self.side, 0, 1)
        self.pickers: list[_Picker] = []
        for lane, title in enumerate(("Left", "Middle", "Right")):
            picker = _Picker()
            picker.setPlaceholderText("Choose a player")
            picker.activated.connect(lambda _index, lane=lane: self._player_picked(lane))
            grid.addWidget(QLabel(title), lane + 1, 0)
            grid.addWidget(picker, lane + 1, 1)
            self.pickers.append(picker)
        layout.addLayout(grid)
        self._offered: Any = None

    def _build_view(self) -> None:
        self.view_box, layout = self._group("5. Start the picture")
        self.sync_hint = _plain()
        self.sync_hint.setStyleSheet("font-weight:bold;")
        layout.addWidget(self.sync_hint)
        self.view_status = _plain()
        layout.addWidget(self.view_status)
        row = QHBoxLayout()
        self.start = self._button("Start picture", self._start_clicked)
        self.stop = self._button("Stop picture", self._stop_clicked)
        self.sync = self._button("Sync now", lambda: self._act("view_sync", {}, clock=True))
        self.sync.setToolTip("Lines the three screens up with the game on your PC")
        self.trim = _Trim()
        self.trim.setRange(-MAX_TRIM, MAX_TRIM)
        self.trim.setSingleStep(0.5)
        self.trim.setDecimals(1)
        self.trim.setSuffix(" s")
        self.trim.setValue(self._settings().threeview.trim_seconds)
        self.trim.setToolTip(
            "Makes up for the time the feed takes to reach OBS. "
            "Higher shows a later moment. Press Sync now to use it."
        )
        self.trim.editingFinished.connect(self._trim_changed)
        for widget in (self.start, self.sync, QLabel("Fine adjustment"), self.trim, self.stop):
            row.addWidget(widget)
        row.addStretch(1)
        layout.addLayout(row)

    def _build_obs(self) -> None:
        _box, layout = self._group("6. Add it to OBS (only once)")
        self.address = _plain()
        layout.addWidget(self.address)
        self.copy = self._button("Copy OBS address", self._copy_clicked)
        self.help = self._button("Show me how", self._help_clicked)
        self._help: ObsHelpDialog | None = None
        row = QHBoxLayout()
        row.addWidget(self.copy, 1)
        row.addWidget(self.help)
        layout.addLayout(row)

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
    def _steering(self) -> bool:
        return self._permitted and self._claims.holds(RESOURCE)

    @property
    def workers(self) -> list[HubCall]:
        """Calls in progress; the window waits for them at close."""
        return list(self._calls.values())

    @property
    def _nodes(self) -> list[dict[str, Any]]:
        return (self._state or {}).get("nodes") or []

    @property
    def _view(self) -> dict[str, Any] | None:
        return (self._state or {}).get("view")

    @property
    def _roster(self) -> list[dict[str, Any]]:
        return (self._state or {}).get("roster") or []

    def confirm(self, text: str) -> bool:
        answer = QMessageBox.question(self, "Three-lane view", text)
        return answer == QMessageBox.StandardButton.Yes

    # ── when to ask ────────────────────────────────────────────────────────
    def showEvent(self, event) -> None:  # noqa: ANN001, N802
        super().showEvent(event)
        for timer in self._timers:
            timer.start()
        self.refresh()
        self.refresh_friends()

    def hideEvent(self, event) -> None:  # noqa: ANN001, N802
        super().hideEvent(event)
        for timer in self._timers:
            timer.stop()

    def shutdown(self) -> None:
        """The window is closing: start nothing more. What runs on the nodes stays."""
        self._closing = True
        for timer in (*self._timers, self._clock_timer):
            timer.stop()
        self.feed_server.close()

    def serve(self, on: bool) -> None:
        """OBS can get the feed on this PC, on the port in the settings."""
        if on and not self._closing:
            self.feed_server.start(self._settings().threeview.port)
        else:
            self.feed_server.stop()
        self.render_all()

    def on_hub_changed(self) -> None:
        user = self._hub.client.user
        server = f"{user.id}/{user.server}" if user is not None else None
        if server != self._server:
            self._server = server
            self._state, self._errors, self._sent, self._friends = None, {}, {}, {}
            self._missed = set()
            if self.isVisible():
                self.refresh()
                self.refresh_friends()
        self.render_all()

    def on_match_state(self, state: MatchState) -> None:
        """Every new state from the game client, also while the tab is not on screen."""
        self._match = state
        self.fill.setEnabled(bool(self._game_players()))

    # ── calls ──────────────────────────────────────────────────────────────
    def refresh(self) -> None:
        self._call(STATUS, self.client.threeview, self._adopt)

    def refresh_friends(self) -> None:
        nodes = self.held
        if not nodes or not self._permitted:
            return

        def ask() -> dict[str, set[str] | None]:
            friends: dict[str, set[str] | None] = {}
            for node in nodes:
                try:
                    friends[node] = {name.casefold() for name in self.client.friends(node)}
                except HubError:
                    friends[node] = None  # its own column says so; the others still show
            return friends

        def done(friends: dict[str, set[str] | None]) -> None:
            missed = {node for node, names in friends.items() if names is None}
            # One missed answer keeps the list before it: it would lock "Join the match".
            for node in missed - self._missed:
                friends[node] = self._friends.get(node) or None
            self._missed = missed
            self._friends = friends

        self._call(FRIENDS, ask, done)

    def _clock_report(self) -> dict[str, float] | None:
        return clock_report(self._match, self._now(), self._settings().threeview.trim_seconds)

    def send_clock(self) -> None:
        if self._steering and self._clock_report() is not None:

            def send() -> None:
                report = self._clock_report()  # as late as possible, for its age
                if report is not None:
                    self.client.control("clock", report)

            self._call(CLOCK, send, lambda _reply: None)
        else:
            self._errors[CLOCK] = ""

    def _act(self, action: str, body: dict[str, Any], clock: bool = False) -> None:
        def act() -> dict[str, Any]:
            # A start or a sync uses the clock of now, not one from five seconds ago.
            report = self._clock_report() if clock else None
            if report is not None:
                self.client.control("clock", report)
            return self.client.control(action, body)

        self._half_chosen = False
        self._call(ACTION, act, self._adopt)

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
                refused.append(exc.detail)
                if key not in QUIET:
                    raise

        worker = HubCall(run)

        def finished() -> None:
            worker.wait()  # `finished` comes just before the thread really ends
            del self._calls[key]
            worker.deleteLater()
            old = server != self._server or (key == STATUS and acted != self._acted)
            if not old:
                self._errors[key] = refused[0] if refused else worker.error
                if key == ACTION:
                    self._acted += 1
                if reply:
                    done(reply[0])
                elif key == STATUS:
                    self._state = None
            self.render_all()
            if self.isVisible() and (old or key == ACTION):
                self.refresh()

        self._calls[key] = worker
        if key not in QUIET:
            self._errors[key] = ""
        worker.finished.connect(finished)
        worker.start()
        if key not in QUIET:
            self.render_all()

    def _adopt(self, state: dict[str, Any]) -> None:
        """The portal's state: the running view's players, or the defaults of a new game."""
        if not isinstance(state.get("nodes"), list):
            return  # an answer without the state; the next look brings it
        self._state = state
        view = self._view
        if view is not None:
            if not self._half_chosen:
                self._side = str(view.get("side"))
                self._chosen = [lane.get("player") for lane in view["lanes"]]
            self._game = state.get("match_id")
            return
        self._half_chosen = False
        game = state.get("match_id") if self._roster else None
        if game != self._game:
            self._game = game
            self._chosen = self._defaults(self._side)

    def _defaults(self, side: str) -> list[str | None]:
        chosen: list[str | None] = []
        for role in ROLES:
            found = [p for p in self._roster if p.get("team") == side and p.get("role") == role]
            chosen.append(str(found[0]["player"]) if len(found) == 1 else None)
        return chosen

    # ── actions ────────────────────────────────────────────────────────────
    def _game_players(self) -> list[str]:
        if self._match.source == "debug":
            return []
        names = [player.riot_id or "" for player in self._match.players]
        return [name for name in names if RIOT_ID.fullmatch(name)][:MAX_NAMES]

    def _fill_clicked(self) -> None:
        if names := self._game_players():
            typed = self.players.toPlainText().split("\n")
            others = {t.strip().casefold() for t in typed if t.strip()}
            others -= {name.casefold() for name in names}
            if others and not self.confirm("Replace the list with the players of this match?"):
                return
            self.players.setPlainText("\n".join(names))
            self._remember(names)

    def eventFilter(self, watched, event) -> bool:  # noqa: ANN001, N802
        if watched is self.players and event.type() == QEvent.Type.FocusOut:
            names, wrong = riot_ids(self.players.toPlainText())
            if not wrong:
                self._remember(names)
        return super().eventFilter(watched, event)

    def _remember(self, names: list[str]) -> None:
        settings = self._settings().threeview
        if settings.players != names:
            settings.players = names
            self._save()

    def _names(self) -> list[str]:
        names, wrong = riot_ids(self.players.toPlainText())
        return [] if wrong else names

    def _send_clicked(self) -> None:
        names = self._names()
        self._remember(names)
        for node in self.held:
            # A node is not asked again for players who are its friends already.
            friends = self._friends.get(node) or set()
            missing = [name for name in names if name.casefold() not in friends]
            if missing:
                self._request_friends(node, missing)

    def _request_friends(self, node: str, names: list[str]) -> None:
        def done(reply: dict[str, Any]) -> None:
            for result in reply.get("results") or []:
                text = "sent" if result.get("ok") else str(result.get("error") or "refused")
                self._sent[(node, str(result.get("name")).casefold())] = text

        body = {"node": node, "names": names}
        self._call(f"send {node}", lambda: self.client.control("friends_request", body), done)

    def _attach_clicked(self) -> None:
        names = self._names()
        self._remember(names)
        self._act("nodes_attach", {"nodes": self.held, "names": names})

    def _retry_clicked(self, node: str) -> None:
        body: dict[str, Any] = {"nodes": [node]}
        if names := self._names():  # else the list that the nodes have already
            self._remember(names)
            body["names"] = names
        self._act("nodes_attach", body)

    def _detach_clicked(self) -> None:
        text = "Leave the match?\n\nThe nodes close the game"
        if self._view is not None:
            text += ", and the view in OBS ends"
        if self.confirm(f"{text}."):
            self._act("nodes_detach", {})

    def _side_picked(self) -> None:
        self._side = str(self.side.currentData())
        self._chosen = self._defaults(self._side)
        self._choice_changed()

    def _player_picked(self, lane: int) -> None:
        self._chosen[lane] = self.pickers[lane].currentData()
        self._choice_changed()

    def _choice(self) -> dict[str, Any]:
        players = {str(lane): name for lane, name in enumerate(self._chosen, 1)}
        return {"side": self._side, "players": players}

    def _choice_changed(self) -> None:
        if self._view is not None:
            if all(self._chosen):
                self._act("view_players", self._choice())
            else:
                self._half_chosen = True
        self.render_all()

    def _start_clicked(self) -> None:
        self._act("view_start", self._choice(), clock=True)

    def _stop_clicked(self) -> None:
        if self.confirm("Stop the picture?\n\nThe three screens disappear from OBS."):
            self._act("view_stop", {})

    def _trim_changed(self) -> None:
        settings = self._settings().threeview
        if settings.trim_seconds != self.trim.value():
            settings.trim_seconds = self.trim.value()
            self._save()
            self.send_clock()

    def _copy_clicked(self) -> None:
        QGuiApplication.clipboard().setText(page_address(self._settings().threeview.port))
        self.copy.setText("Copied")
        QTimer.singleShot(2000, self.copy, lambda: self.copy.setText("Copy OBS address"))

    def _help_clicked(self) -> None:
        if self._help is None:
            self._help = ObsHelpDialog(self.window(), self._copy_clicked)
        self._help.show()
        self._help.raise_()

    # ── what comes next ────────────────────────────────────────────────────
    def lead_to_next_step(self) -> None:
        """Bring the first unfinished step to the top, once it is known who has accepted."""
        self._leading = True
        self._lead()

    def _next_step(self) -> QGroupBox | None:
        names = {name.casefold() for name in self._names()}
        if not names:
            return self.players_box
        nodes = self.held
        if not self._friends.keys() >= set(nodes):
            return None  # the nodes are still being asked
        if any(self._friends[node] is None for node in nodes):
            return None  # or still starting
        if all(names & (self._friends[node] or set()) for node in nodes):
            return self.attach_box
        return self.friends_box

    def _lead(self) -> None:
        if not self._leading or (step := self._next_step()) is None:
            return
        self._leading = False
        # Boxes and labels that were just filled or hidden get their new heights first.
        QTimer.singleShot(50, self, lambda: self._scroll.verticalScrollBar().setValue(step.y()))

    # ── drawing ────────────────────────────────────────────────────────────
    def render_all(self) -> None:
        if self._steering and not self._closing:
            if not self._clock_timer.isActive():
                self._clock_timer.start()
        else:
            self._clock_timer.stop()
        ready = self._permitted and self._claims.holds(RESOURCE) and len(self.held) == NODES
        if not self._permitted:
            self.hint.setText(
                "Only people with the three-lane view permission can use this. "
                "An admin gives it on the Admin tab."
            )
        else:
            self.hint.setText(
                "To use this, tick Three-lane view on the Claim tab first. "
                "Its three nodes are picked for you."
            )
        self.hint.setVisible(not ready)
        text = "\n".join(dict.fromkeys(e for e in self._errors.values() if e))
        self.error.setText(text)
        self.error.setVisible(bool(text))

        names, wrong = riot_ids(self.players.toPlainText())
        self.wrong.setText(wrong)
        self.wrong.setVisible(bool(wrong))
        self.fill.setEnabled(bool(self._game_players()))
        self._render_friends(names[:MAX_NAMES], not wrong)
        self._render_attach(ready, [] if wrong else names)
        self._render_lanes()
        self._render_view()
        trouble = self.feed_server.error or (BLOCKED if self.feed_server.blocked else "")
        self.address.setText(
            trouble
            or "Add this as a Browser Source, 1920 × 1080: "
            + page_address(self._settings().threeview.port)
            # OBS tries less and less often when it was opened long before LeagueCastAssist.
            + "\nNo picture? Click Refresh on this source in OBS."
        )
        self.address.setStyleSheet(ERROR if trouble else "")
        self.copy.setEnabled(not self.feed_server.error)
        self._lead()

    def _render_friends(self, players: list[str], valid: bool) -> None:
        nodes = self.held
        sending = any(key.startswith("send ") for key in self._calls)
        self.friends_box.setEnabled(self._permitted and bool(nodes) and valid)
        if self.isVisible() and not self._friends.keys() >= set(nodes):
            self.refresh_friends()  # a node was just claimed
        self.send.setEnabled(not sending)
        self.send.setText("Sending…" if sending else "Send friend requests")
        if (nodes, players) != self._shown:
            self._shown = (nodes, players)
            _clear(self._friend_grid)
            self.cells = {}
            for column, node in enumerate(nodes if players else [], 1):
                self._friend_grid.addWidget(_plain(node), 0, column)
            for row, player in enumerate(players if nodes else [], 1):
                self._friend_grid.addWidget(_plain(player), row, 0)
                for column, node in enumerate(nodes, 1):
                    cell = self.cells[(node, player)] = _plain()
                    self._friend_grid.addWidget(cell, row, column)
        for (node, player), cell in self.cells.items():
            friends, name = self._friends.get(node), player.casefold()
            if friends is not None and name in friends:
                text = "accepted"
            elif friends is None:
                asked = node in self._friends
                text = self._sent.get((node, name)) or (
                    "starting, or League does not answer" if asked else "checking"
                )
            else:
                text = self._sent.get((node, name)) or "not a friend"
            cell.setText(text)

    def _render_attach(self, ready: bool, names: list[str]) -> None:
        nodes, busy = self._nodes, ACTION in self._calls
        live = any(node.get("phase") != "failed" for node in nodes)
        wanted = {name.casefold() for name in names}
        lonely = [node for node in self.held if not wanted & (self._friends.get(node) or set())]
        self.attach_box.setEnabled(ready)
        self.attach.setEnabled(not busy and not live and not lonely and self._state is not None)
        self.detach.setEnabled(not busy and bool(nodes))
        text = ""
        starting = [node for node in lonely if self._friends.get(node) is None]
        if ready and starting and not live:
            text = (
                f"Waiting for {and_list(starting)} to start. LCA then checks who has accepted."
            )
        elif ready and lonely and not live:
            text = f"Nobody on the list has accepted {and_list(lonely)} yet."
        self.attach_hint.setText(text)
        self.attach_hint.setVisible(bool(text))
        shown = [str(node["node"]) for node in nodes]
        if shown != list(self.node_labels):
            _clear(self._node_grid)
            self.node_labels, self.retry = {}, {}
            for row, name in enumerate(shown):
                self.node_labels[name] = _plain()
                self._node_grid.addWidget(self.node_labels[name], row, 0)
                self.retry[name] = self._button("Retry", lambda n=name: self._retry_clicked(n))
                self._node_grid.addWidget(self.retry[name], row, 1)
        for node in nodes:
            name = str(node["node"])
            self.node_labels[name].setText(f"{name}: {phase_text(node)}")
            self.retry[name].setVisible(node.get("phase") == "failed")
            self.retry[name].setEnabled(not busy)

    @property
    def _attached(self) -> bool:
        nodes = self._nodes
        return len(nodes) == NODES and all(node.get("phase") == "attached" for node in nodes)

    def _render_lanes(self) -> None:
        can = self._steering and (self._attached or self._view is not None)
        self.lanes_box.setEnabled(can and ACTION not in self._calls)
        self.side.setCurrentIndex(self.side.findData(self._side))
        offered = [
            (
                f"{str(player.get('team')).capitalize()} "
                f"{ROLE_NAMES.get(str(player.get('role')), 'player')}: {player['player']}"
                + (f" ({player['champion']})" if player.get("champion") else ""),
                str(player["player"]),
            )
            for player in self._roster
        ]
        known = {name for _title, name in offered}
        offered += [(name, name) for name in self._chosen if name and name not in known]
        if offered != self._offered:
            self._offered = offered
            for picker in self.pickers:
                picker.clear()
                for title, name in offered:
                    picker.addItem(title, name)
        for picker, name in zip(self.pickers, self._chosen, strict=True):
            picker.setCurrentIndex(picker.findData(name) if name else -1)

    def _render_view(self) -> None:
        view, busy = self._view, ACTION in self._calls
        self.view_box.setEnabled(self._steering)
        self.start.setEnabled(
            not busy and view is None and self._attached and all(self._chosen)
        )
        self.stop.setEnabled(not busy and view is not None)
        self.sync.setEnabled(not busy and view is not None)
        if view is None:
            hint, text = "", "The picture is not running."
            if self._steering and not self.start.isEnabled() and not busy:
                text += (
                    " First the nodes join the match (step 3), then you choose three players "
                    "(step 4)."
                )
        else:
            hint = sync_text(view, self._clock_report() is not None, self._match.playing)
            lines = ["The view is running." if view.get("running") else "The view is starting."]
            lines += [lane_text(lane) for lane in view.get("lanes") or []]
            text = "\n".join(lines)
        self.sync_hint.setText(hint)
        self.sync_hint.setVisible(bool(hint))
        self.view_status.setText(text)


def _clear(grid: QGridLayout) -> None:
    while grid.count():
        widget = grid.takeAt(0).widget()
        widget.hide()
        widget.deleteLater()
