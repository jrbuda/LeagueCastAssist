"""The bar under the Match tab: whose match this is, and "Sync clock with producer"."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QSpinBox, QWidget

from league_cast_assist.data.playback_sync import PlaybackSync, SyncError
from league_cast_assist.data.room_match import RoomMatch
from league_cast_assist.hub.clock_sync import format_clock
from league_cast_assist.models import MatchState

LOGGER = logging.getLogger(__name__)

MAX_DELAY = 120
RESULT_MS = 15_000


class RoomMatchBar(QWidget):
    delay_changed = Signal(int)
    _synced = Signal(str)  # from the thread that does it

    def __init__(
        self,
        room: RoomMatch,
        delay: int = 0,
        make_sync: Callable[..., Any] = PlaybackSync,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._room = room
        self._make_sync = make_sync
        # Whether this user lets LCA change League's setting; the main window knows.
        self.may_change_league: Callable[[], bool] = lambda: True
        self._state = MatchState()
        self._busy = False
        self._result = ""

        row = QHBoxLayout(self)
        row.setContentsMargins(8, 2, 8, 2)
        self.text = QLabel()
        self.text.setObjectName("Muted")
        self.text.setWordWrap(True)
        row.addWidget(self.text, 1)

        self.delay_label = QLabel("Show it")
        self.delay = QSpinBox()
        self.delay.setRange(0, MAX_DELAY)
        self.delay.setSuffix(" s later")
        self.delay.setValue(delay)
        self.delay.setToolTip(
            "If a kill shows here before you see it on your stream, make this larger."
        )
        self.delay.valueChanged.connect(self._delay_changed)
        row.addWidget(self.delay_label)
        row.addWidget(self.delay)

        self.sync = QPushButton("Sync clock with producer")
        self.sync.clicked.connect(self._sync_clicked)
        row.addWidget(self.sync)

        self._synced.connect(self._show_result)
        self._room.delay = float(delay)
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        self.refresh()

    def on_match_state(self, state: MatchState) -> None:
        self._state = state
        self.refresh()

    def refresh(self) -> None:
        shared = self._room.newest
        self.setVisible(shared is not None or self._busy or bool(self._result))
        own_game = self._state.source == "liveclient"
        can_sync = own_game and not self._state.playing and self._room.fresh
        self.sync.setEnabled(can_sync and not self._busy)
        self.sync.setText("Syncing…" if self._busy else "Sync clock with producer")
        self.sync.setToolTip(
            "Moves your spectator game to the moment the producer's game shows"
            if can_sync
            else "For when you spectate the match yourself: open it in League first"
        )
        self.delay_label.setVisible(not own_game)
        self.delay.setVisible(not own_game)
        if self._result:
            self.text.setText(self._result)
        elif shared is not None:
            self.text.setText(self._describe(shared.sender, own_game))

    def _describe(self, sender: str, own_game: bool) -> str:
        now = self._room.clock_now()
        if now is None:
            return f"No news from {sender} for a while. Showing the last of it."
        clock = format_clock(now)
        paused = " (paused)" if self._room.paused else ""
        if own_game:
            return f"This is your own game. The producer's is at {clock}{paused}."
        if not self._room.delay:
            return f"Match from {sender}, at {clock}{paused}. You do not need to spectate."
        shown = self._room.clock_shown()
        theirs = f"{sender} is at {clock}{paused}."
        if shown is None:
            return f"The match shows here in a moment. {theirs}"
        return f"Showing {format_clock(shown)}. {theirs} You do not need to spectate."

    def _delay_changed(self, seconds: int) -> None:
        self._room.delay = float(seconds)
        self.delay_changed.emit(seconds)

    # ── sync ───────────────────────────────────────────────────────────────
    def _sync_clicked(self) -> None:
        shared = self._room.newest
        if self._busy or shared is None:
            return
        self._busy, self._result = True, ""
        self.refresh()
        job = self._make_sync(
            self._room.clock_now, allowed=self.may_change_league()
        )
        paused = self._room.paused

        def run() -> None:
            try:
                text = job.run(shared.data, paused)
            except SyncError as error:
                text = str(error)
            except Exception:  # noqa: BLE001 - the button must come back
                LOGGER.exception("Clock sync failed")
                text = "That did not work. Try it once more."
            try:
                self._synced.emit(text)
            except RuntimeError:
                pass  # LCA was closed meanwhile

        threading.Thread(target=run, name="lca-clock-sync", daemon=True).start()

    def _show_result(self, text: str) -> None:
        self._busy, self._result = False, text
        self.refresh()
        QTimer.singleShot(RESULT_MS, self, lambda: self._forget_result(text))

    def _forget_result(self, text: str) -> None:
        if self._result == text:
            self._result = ""
            self.refresh()
