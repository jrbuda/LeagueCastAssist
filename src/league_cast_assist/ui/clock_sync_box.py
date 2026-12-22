"""The "Sync clocks" box: type the live clock, and the game client supplies the other."""

from __future__ import annotations

import time
from collections.abc import Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QGroupBox, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout

from league_cast_assist.hub.clock_sync import SpectatorClock, format_clock, parse_clock

NO_GAME = "No spectator game running"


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
        row = QHBoxLayout()
        self.live = QLineEdit()
        self.live.setPlaceholderText("12:34")
        self.live.setMaximumWidth(90)
        self.live.setToolTip(
            "Type a time the live game is about to reach, and press Send when it does"
        )
        self.live.returnPressed.connect(self._send_clicked)
        self.spectator = QLabel()
        self.send = QPushButton("Send")
        self.send.setToolTip("Sets the delay of every relay to the difference")
        self.send.clicked.connect(self._send_clicked)
        self.clear = QPushButton("Clear")
        self.clear.setToolTip("Forget the clocks. The delay stays as it is")
        self.clear.clicked.connect(lambda _checked=False: clear())
        row.addWidget(QLabel("Live game"))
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
        seconds = self.clock.seconds(self.now())
        self.spectator.setText(
            NO_GAME if seconds is None else f"Spectator {format_clock(seconds)}"
        )
        self.send.setEnabled(seconds is not None and not self._busy)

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
        if spectator is None or self._busy:
            return
        try:
            live = parse_clock(self.live.text())
        except ValueError as exc:
            self.show_note(str(exc), error=True)
            return
        self._send(live, round(spectator))
