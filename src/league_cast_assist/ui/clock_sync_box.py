"""The "Sync clocks" box: type the live clock, and the game client supplies the other."""

from __future__ import annotations

import time
from collections.abc import Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QGroupBox, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout

from league_cast_assist.hub.clock_sync import SpectatorClock, format_clock, parse_clock
from league_cast_assist.ui.hints import muted

NO_GAME = "No spectator game running"
YELLOW = "background:#5c4b00;color:#fff3c4;padding:6px;border-radius:4px;"


class ClockSyncBox(QGroupBox):
    """``send`` gets the live and the spectator clock in seconds, read at the same instant."""

    def __init__(
        self, send: Callable[[int, int], object], clear: Callable[[], object]
    ) -> None:
        super().__init__("Sync clocks")
        self._send = send
        self.clock = SpectatorClock()
        self.now: Callable[[], float] = time.monotonic
        self._busy = False

        layout = QVBoxLayout(self)
        layout.addWidget(
            muted(
                "Finds the voice delay for you: type the clock of the players' live game. "
                "LCA reads the clock of your spectator game by itself."
            )
        )
        row = QHBoxLayout()
        self.live = QLineEdit()
        self.live.setPlaceholderText("12:34")
        self.live.setMaximumWidth(90)
        self.live.setToolTip(
            "Type a time the live game is about to reach, and press the button when it does.\n"
            "Not while the live game is paused: wait until both games run again."
        )
        self.live.returnPressed.connect(self._send_clicked)
        self.spectator = QLabel()
        self.send = QPushButton("Set delay from clocks")
        self.send.setToolTip("Uses the difference between the two clocks as the voice delay")
        self.send.clicked.connect(self._send_clicked)
        self.clear = QPushButton("Clear")
        self.clear.setToolTip("Forget the clocks. The delay stays as it is")
        self.clear.clicked.connect(lambda _checked=False: clear())
        row.addWidget(QLabel("Live game clock"))
        row.addWidget(self.live)
        row.addWidget(self.spectator)
        row.addWidget(self.send)
        row.addWidget(self.clear)
        row.addStretch(1)
        layout.addLayout(row)
        self.note = QLabel()
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.show_note("")
        self.drift = QLabel()
        self.drift.setTextFormat(Qt.TextFormat.PlainText)
        self.drift.setWordWrap(True)
        self.drift.setStyleSheet(YELLOW)
        self.drift.hide()
        layout.addWidget(self.drift)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self.tick)

    def showEvent(self, event) -> None:  # noqa: ANN001, N802
        super().showEvent(event)
        self._timer.start()
        self.tick()

    def hideEvent(self, event) -> None:  # noqa: ANN001, N802
        super().hideEvent(event)
        self._timer.stop()

    def tick(self) -> None:
        now = self.now()
        seconds, paused = self.clock.seconds(now), self.clock.paused
        text = NO_GAME if seconds is None else f"Spectator {format_clock(seconds)}"
        self.spectator.setText(f"{text} (paused)" if seconds is not None and paused else text)
        self.send.setEnabled(self._can_send(seconds))

        drift = self.clock.drift(now)
        if drift:
            side = "behind" if drift < 0 else "ahead of"
            todo = "Sync again once both games are running" if paused else "Sync again"
            gap = format_clock(round(abs(drift)))
            self.drift.setText(
                f"The spectator clock is {gap} {side} where it was at the "
                f"last sync, after a pause or a jump. {todo}."
            )
        self.drift.setVisible(bool(drift))

    def _can_send(self, seconds: float | None) -> bool:
        # While one game stands still the difference between the clocks is not the delay.
        return seconds is not None and not self.clock.paused and not self._busy

    def render(self, *, allowed: bool, busy: bool) -> None:
        self._busy = busy
        self.setEnabled(allowed)
        self.clear.setEnabled(not busy)
        self.tick()

    def show_note(self, text: str, *, error: bool = False) -> None:
        self.note.setText(text)
        self.note.setStyleSheet("color:#ff8a8a;" if error else "")
        self.note.setVisible(bool(text))

    def _send_clicked(self) -> None:
        spectator = self.clock.seconds(self.now())  # first: this is the instant that counts
        if spectator is None or not self._can_send(spectator):
            return
        try:
            live = parse_clock(self.live.text())
        except ValueError as exc:
            self.show_note(str(exc), error=True)
            return
        self._send(live, round(spectator))
