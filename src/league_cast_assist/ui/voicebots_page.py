"""The VoiceBots sub-tab: run both relay pairs without the web panel (contract §11.1)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.hub.claims import ClaimSession
from league_cast_assist.hub.errors import HubError
from league_cast_assist.hub.voicebots import MAX_DELAY, MIN_DELAY, SERVICE, VoiceBotsClient
from league_cast_assist.models import MatchState
from league_cast_assist.ui.clock_sync_box import ClockSyncBox
from league_cast_assist.ui.hints import TODO, muted
from league_cast_assist.ui.hub_session import HubCall, HubSession

POLL_MS = 2000
RED_LABEL = "background:#a32020;color:white;font-weight:bold;padding:4px 10px;border-radius:4px;"
GREEN_LABEL = "background:#1d7a3a;color:white;font-weight:bold;padding:4px 10px;border-radius:4px;"
ERROR = "color:#ff8a8a;"

SERVER = "server"  # the key of actions on every relay at once
CLOCKS = "clocks"
NEW_GAME = "new game"


def _plain(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


class _Picker(QComboBox):
    """Scrolling the page must not change a channel, so the wheel is left to the page."""

    def wheelEvent(self, event) -> None:  # noqa: ANN001, N802
        event.ignore()


class RelayCard(QGroupBox):
    def __init__(self, page: VoiceBotsPage, relay: dict[str, Any]) -> None:
        super().__init__(str(relay.get("label") or relay["id"]))
        self._page = page
        self.relay = relay
        self.relay_id = str(relay["id"])
        self._listed: list[dict[str, Any]] | None = None

        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.state = _plain()
        self.sound = QLabel()
        top.addWidget(self.state, 1)
        top.addWidget(self.sound)
        layout.addLayout(top)

        form = QFormLayout()
        self.team = _Picker()
        self.endpoint = _Picker()
        for combo in (self.team, self.endpoint):
            combo.setMinimumContentsLength(16)
            combo.activated.connect(lambda _i: self._channels_picked())
        form.addRow("Listens to (team)", self.team)
        form.addRow("Plays in (casters)", self.endpoint)
        layout.addLayout(form)

        row = QHBoxLayout()
        client = page.client
        self.start = self._button("Start", lambda: page.act(self.relay_id, client.start))
        self.stop = self._button("Stop", lambda: page.act(self.relay_id, client.stop))
        self.mute = self._button("Mute", lambda: page.act(self.relay_id, client.mute))
        self.unmute = self._button("Unmute", self._unmute_clicked)
        self.reset = self._button("Reset", lambda: page.act(self.relay_id, client.reset))
        self.start.setToolTip("The bots join both voice channels and start listening")
        self.stop.setToolTip("The bots leave both voice channels")
        self.mute.setToolTip("The casters stop hearing this team; the bots stay connected")
        self.unmute.setToolTip("The casters hear this team again")
        self.reset.setToolTip(
            "Throws away the voice that is waiting to be played. Helps when it is out of step."
        )
        for button in (self.start, self.stop, self.mute, self.unmute, self.reset):
            row.addWidget(button)
        row.addStretch(1)
        layout.addLayout(row)

        self.error = _plain()
        self.error.setStyleSheet(ERROR)
        layout.addWidget(self.error)

    def _button(self, text: str, clicked: Callable[[], object]) -> QPushButton:
        button = QPushButton(text)
        button.clicked.connect(lambda _checked=False: clicked())
        return button

    # ── actions ────────────────────────────────────────────────────────────
    def _unmute_clicked(self) -> None:
        if self._page.live_game() and not self._page.confirm(
            f"A game is live. Unmute {self.title()}?"
        ):
            return
        self._page.act(self.relay_id, self._page.client.unmute)

    def _channels_picked(self) -> None:
        team, endpoint = self.team.currentData(), self.endpoint.currentData()
        if team and endpoint:
            self._page.act(
                self.relay_id,
                lambda relay: self._page.client.set_channels(relay, team, endpoint),
                self._channels_saved,
            )

    def _channels_saved(self, reply: dict[str, Any]) -> None:
        self.relay = {**self.relay, "channels": reply["channels"]}

    # ── drawing ────────────────────────────────────────────────────────────
    def render(self, *, current: bool, allowed: bool, busy: bool, error: str) -> None:
        """``current`` is False when the last status is too old to be trusted."""
        relay = self.relay
        running = bool(relay.get("running"))
        report = (relay.get("player") or {}).get("report") or {}
        muted = report.get("muted")

        if not current:
            self.state.setText("Unknown")
        elif relay.get("failed") and not running:
            self.state.setText("Failed to start")
        elif running:
            text = "Starting" if not report or report.get("starting") else "Running"
            self.state.setText(f"{text}, delay {relay.get('delaySeconds')} s")
        else:
            reason = (relay.get("stopReason") or {}).get("detail")
            self.state.setText(f"Stopped. {reason}" if reason else "Stopped")

        known = current and running and isinstance(muted, bool)
        self.sound.setVisible(known)
        if known:
            self.sound.setText("MUTED" if muted else "LIVE")
            self.sound.setStyleSheet(RED_LABEL if muted else GREEN_LABEL)

        # With an unknown state nothing is ruled out: Stop and Mute must stay in reach.
        can = allowed and not busy
        self.start.setEnabled(can and not (current and running))
        for button in (self.stop, self.mute, self.unmute, self.reset):
            button.setEnabled(can and (running or not current))
        self._render_channels(can and not running)
        self.error.setText(error)
        self.error.setVisible(bool(error))

    def _render_channels(self, enabled: bool) -> None:
        listed = self._page.channel_list
        for combo, key in ((self.team, "team"), (self.endpoint, "endpoint")):
            if combo.view().isVisible():
                continue  # never move the list under the mouse
            if listed is not self._listed:
                combo.clear()
                for channel in listed or []:
                    self._add(combo, channel)
            saved = ((self.relay.get("channels") or {}).get(key)) or {}
            index = self._find(combo, saved.get("id"))
            if index < 0 and saved.get("id"):  # deleted, or the list is not here yet
                self._add(combo, saved)
                index = combo.count() - 1
            if enabled or not self._page.is_busy(self.relay_id):
                combo.setCurrentIndex(index)
            combo.setEnabled(enabled and bool(listed))
            combo.setToolTip(
                "Stop this relay to change its channels" if self.relay.get("running") else ""
            )
        self._listed = listed

    @staticmethod
    def _add(combo: QComboBox, channel: dict[str, Any]) -> None:
        name = str(channel.get("name") or channel["id"])
        parent = channel.get("parentName")
        text = f"{parent} / {name}" if parent else name
        refused = channel.get("canConnect") is False
        combo.addItem(
            f"{text} (bot has no access)" if refused else text,
            {"id": str(channel["id"]), "name": name},
        )
        if refused:
            combo.model().item(combo.count() - 1).setEnabled(False)

    @staticmethod
    def _find(combo: QComboBox, channel_id: object) -> int:
        for index in range(combo.count()):
            if combo.itemData(index)["id"] == str(channel_id):
                return index
        return -1


class VoiceBotsPage(QWidget):
    """Asks the panel for its status only while the tab is on screen."""

    def __init__(
        self,
        hub: HubSession,
        claims: ClaimSession,
        live_game: Callable[[], bool] = lambda: False,
        client: VoiceBotsClient | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._hub = hub
        self._claims = claims
        self.live_game = live_game
        self.client = client or VoiceBotsClient(hub.client, claims)
        self.channel_list: list[dict[str, Any]] | None = None
        self.cards: dict[str, RelayCard] = {}
        self._server: str | None = None
        self._current = False
        self._closing = False
        self._acted = 0  # actions finished, to tell a status from before one
        self._calls: dict[str, HubCall] = {}  # one per relay, plus SERVER, "status", "channels"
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
                "The bots listen to each team's Discord voice and play it to the casters, "
                "delayed so that it matches the game you show."
            )
        )
        self.hint = _plain("To use these, tick VoiceBots on the Claim tab first.")
        self.hint.setStyleSheet(TODO)
        layout.addWidget(self.hint)

        row = QHBoxLayout()
        self.start_all = QPushButton("Start all")
        self.start_all.clicked.connect(
            lambda: self.act(SERVER, lambda _key: self.client.start_all())
        )
        self.stop_all = QPushButton("Stop all")
        self.stop_all.clicked.connect(
            lambda: self.act(SERVER, lambda _key: self.client.stop_all())
        )
        self.delay = QSpinBox()
        self.delay.setRange(MIN_DELAY, MAX_DELAY)
        self.delay.setSuffix(" s")
        self._delay_edited = False
        self.delay.valueChanged.connect(self._on_delay_edited)
        self.set_delay = QPushButton("Set delay")
        self.set_delay.clicked.connect(self._set_delay_clicked)
        row.addWidget(self.start_all)
        row.addWidget(self.stop_all)
        row.addSpacing(16)
        self.start_all.setToolTip("Starts the bots of both teams")
        self.stop_all.setToolTip("Stops the bots of both teams")
        self.delay.setToolTip(
            "How much later the casters hear the teams. It should equal the spectator delay "
            "of the game you show. Sync clocks works it out for you."
        )
        row.addWidget(QLabel("Voice delay, both teams"))
        row.addWidget(self.delay)
        row.addWidget(self.set_delay)
        self.delay_note = QLabel("Not set yet: press Set delay.")
        self.delay_note.setStyleSheet(TODO)
        self.delay_note.hide()
        row.addWidget(self.delay_note)
        row.addStretch(1)
        layout.addLayout(row)

        self.error = _plain()
        self.error.setStyleSheet(ERROR)
        layout.addWidget(self.error)
        self.clocks = ClockSyncBox(self._send_clocks, self._clear_clocks)
        layout.addWidget(self.clocks)
        self._card_layout = QVBoxLayout()
        layout.addLayout(self._card_layout)
        layout.addStretch(1)

        self._timer = QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self.refresh)
        self.render_all()

    @property
    def workers(self) -> list[HubCall]:
        """Calls in progress; the window waits for them at close."""
        return list(self._calls.values())

    def is_busy(self, key: str) -> bool:
        return key in self._calls

    def confirm(self, text: str) -> bool:
        answer = QMessageBox.question(self, "VoiceBots", text)
        return answer == QMessageBox.StandardButton.Yes

    # ── when to ask ────────────────────────────────────────────────────────
    def showEvent(self, event) -> None:  # noqa: ANN001, N802
        super().showEvent(event)
        self._current = False  # what was on screen last time is old
        self.render_all()
        self._timer.start()
        self.refresh()
        self._load_channels()

    def hideEvent(self, event) -> None:  # noqa: ANN001, N802
        super().hideEvent(event)
        self._timer.stop()

    def shutdown(self) -> None:
        """The window is closing: start nothing more."""
        self._closing = True
        self._timer.stop()

    def on_hub_changed(self) -> None:
        """Another sign-in or Discord server: nothing of the last one may stay on screen."""
        user = self._hub.client.user
        server = f"{user.id}/{user.server}" if user is not None else None
        if server == self._server:
            return
        self._server = server
        self._forget()
        if self.isVisible():
            self.refresh()
            self._load_channels()

    def _forget(self) -> None:
        for card in self.cards.values():
            card.hide()
            card.deleteLater()
        self.cards = {}
        self.channel_list = None
        self._current = False
        self._delay_edited = False
        self._errors = {}
        self.clocks.clock.mark_synced(None)
        self.clocks.show_note("")
        self.render_all()

    # ── calls ──────────────────────────────────────────────────────────────
    def refresh(self) -> None:
        self._call("status", self.client.status, self._on_status)

    def _load_channels(self) -> None:
        self._call("channels", self.client.channels, self._on_channels)

    def act(
        self,
        key: str,
        call: Callable[[str], object],
        done: Callable[[Any], object] = lambda _reply: None,
    ) -> None:
        self._call(key, lambda: call(key), done)

    def _call(
        self, key: str, call: Callable[[], Any], done: Callable[[Any], object]
    ) -> None:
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
                if key != "status":  # every 2 s; the page shows it, the log need not
                    raise

        worker = HubCall(run)

        def finished() -> None:
            worker.wait()  # `finished` comes just before the thread really ends
            del self._calls[key]
            worker.deleteLater()
            if server != self._server:
                # An answer about the previous server.
                if self.isVisible() and key in ("status", "channels"):
                    self.refresh() if key == "status" else self._load_channels()
                return
            reading = key in ("status", "channels")
            if key == "status" and acted != self._acted:
                # Asked before an action finished, so it may show the state before it.
                if self.isVisible():
                    self.refresh()
                return
            if not reading:
                self._acted += 1
            self._errors[key] = refused[0] if refused else worker.error
            if key in (CLOCKS, NEW_GAME) and self._errors[key]:
                self.clocks.show_note(self._errors[key], error=True)
            if key == "status":
                self._current = bool(reply)
            if reply:
                done(reply[0])
            self.render_all()
            if not reading and self.isVisible():
                self.refresh()  # show what the action did, not two seconds later

        self._calls[key] = worker
        worker.finished.connect(finished)
        worker.start()
        if key != "status":
            self.render_all()

    def _on_status(self, status: dict[str, Any]) -> None:
        relays = {str(relay["id"]): relay for relay in status["relays"]}
        for relay_id in [r for r in self.cards if r not in relays]:
            card = self.cards.pop(relay_id)
            card.hide()
            card.deleteLater()
        for relay_id, relay in relays.items():
            if relay_id in self.cards:
                self.cards[relay_id].relay = relay
            else:
                self.cards[relay_id] = RelayCard(self, relay)
                self._card_layout.addWidget(self.cards[relay_id])
                self.cards[relay_id].show()  # now, not when Qt gets round to it
        if relays and not self._delay_edited and SERVER not in self._calls:
            seconds = next(iter(relays.values())).get("delaySeconds")
            if isinstance(seconds, int | float):
                self.delay.blockSignals(True)
                self.delay.setValue(round(seconds))
                self.delay.blockSignals(False)

    def _on_channels(self, channels: list[dict[str, Any]]) -> None:
        self.channel_list = channels

    def _on_delay_edited(self) -> None:
        self._delay_edited = True
        self.delay_note.show()

    def _set_delay_clicked(self) -> None:
        self.delay.interpretText()
        seconds = self.delay.value()

        def done(_reply: Any) -> None:
            self._delay_edited = False  # follow the panel again

        self._call(SERVER, lambda: self.client.set_delay(seconds), done)

    # ── clocks ─────────────────────────────────────────────────────────────
    def on_match_state(self, state: MatchState) -> None:
        """Every new state from the game client, also while the tab is not on screen."""
        if self.clocks.clock.update(state) and self._claims.holds(SERVICE):
            # The readings of the last game mean nothing in this one.
            self._call(
                NEW_GAME,
                self.client.clear_clocks,
                lambda _reply: self.clocks.show_note("New game: the clocks were cleared."),
            )

    def _send_clocks(self, live: int, spectator: int) -> None:
        read_at = self.clocks.now()

        def done(reply: dict[str, Any]) -> None:
            self._delay_edited = False
            self.clocks.clock.mark_synced(spectator, read_at)
            self.clocks.show_note(f"Delay set to {reply.get('delaySeconds')} s.")

        self._call(CLOCKS, lambda: self.client.sync_clocks(live, spectator), done)

    def _clear_clocks(self) -> None:
        def done(_reply: Any) -> None:
            self.clocks.clock.mark_synced(None)
            self.clocks.show_note("Clocks cleared.")

        self._call(CLOCKS, self.client.clear_clocks, done)

    # ── drawing ────────────────────────────────────────────────────────────
    def render_all(self) -> None:
        allowed = self._claims.holds(SERVICE)
        self.hint.setVisible(not allowed)
        self.delay_note.setVisible(self._delay_edited)
        for button in (self.start_all, self.stop_all, self.set_delay):
            button.setEnabled(allowed and SERVER not in self._calls)
        self.delay.setEnabled(allowed)
        self.clocks.render(allowed=allowed, busy=CLOCKS in self._calls)
        shown = [self._errors.get(key, "") for key in ("status", "channels", SERVER)]
        text = "\n".join(dict.fromkeys(e for e in shown if e))
        self.error.setText(text)
        self.error.setVisible(bool(text))
        for relay_id, card in self.cards.items():
            card.render(
                current=self._current,
                allowed=allowed,
                busy=relay_id in self._calls,
                error=self._errors.get(relay_id, ""),
            )
