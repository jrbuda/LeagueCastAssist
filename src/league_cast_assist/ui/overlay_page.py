"""The Overlay sub-tab: what is published for the Twitch overlay (contract §11.2)."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QFormLayout, QLabel, QVBoxLayout, QWidget

from league_cast_assist.hub.errors import HubError
from league_cast_assist.overlay.publisher import OverlayPublisher
from league_cast_assist.ui.hints import TODO, muted
from league_cast_assist.ui.hub_session import HubCall

POLL_MS = 5000
NONE = "–"


class OverlayPage(QWidget):
    """Publishing follows the claim. The relay is asked only while the tab is on screen."""

    def __init__(self, publisher: OverlayPublisher, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._publisher = publisher
        self._call: HubCall | None = None
        self._closing = False
        self._health = ""
        self._health_channel: str | None = None

        layout = QVBoxLayout(self)
        layout.addWidget(
            muted(
                "Lets viewers hover over the champions on Twitch to see their details. "
                "While you hold the claim, LCA sends the game by itself: there is nothing to "
                "set here."
            )
        )
        self.hint = QLabel("To use this, tick Overlay on the Claim tab first.")
        self.hint.setStyleSheet(TODO)
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        self.order = QLabel(
            "The game does not say who plays which role, so the cards follow the game's own "
            "order. Please hover over a few champions on Twitch: if a card belongs to another "
            "player, put the players in the usual order (top, jungle, mid, bot, support)."
        )
        self.order.setStyleSheet(TODO)
        self.order.setWordWrap(True)
        layout.addWidget(self.order)
        form = QFormLayout()
        self.channel, self.publishing, self.last, self.relay = (QLabel() for _ in range(4))
        for title, label in (
            ("Twitch channel", self.channel),
            ("Sending", self.publishing),
            ("Last sent", self.last),
            ("Overlay server", self.relay),
        ):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            form.addRow(title, label)
        layout.addLayout(form)
        layout.addStretch(1)

        self._timer = QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self.refresh)
        self.render_all()

    @property
    def workers(self) -> list[HubCall]:
        """The call in progress, if any; the window waits for it at close."""
        return [self._call] if self._call is not None else []

    def showEvent(self, event) -> None:  # noqa: ANN001, N802
        super().showEvent(event)
        self._health = ""  # what was on screen last time is old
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

    def refresh(self) -> None:
        channel = self._publisher.channel
        if self._call is not None or channel is None or self._closing:
            return
        answer: list[str] = []

        def ask() -> None:
            try:
                answer.append(_health_text(self._publisher.health(channel)))
            except HubError as exc:  # every 5 s; the page shows it, the log need not
                answer.append(exc.detail)

        call = HubCall(ask)

        def finished() -> None:
            call.wait()  # `finished` comes just before the thread really ends
            self._call = None
            call.deleteLater()
            self._health = answer[0] if answer else call.error
            self._health_channel = channel
            self.render_all()

        self._call = call
        call.finished.connect(finished)
        call.start()

    def render_all(self) -> None:
        channel, last = self._publisher.channel, self._publisher.last
        self.hint.setVisible(channel is None)
        self.order.setVisible(
            channel is not None and last is not None and not last.error and not last.order_known
        )
        self.channel.setText(channel or NONE)
        self.publishing.setText("On" if channel else "Off")
        if channel is None or last is None or last.channel != channel:
            self.last.setText(NONE)
        else:
            result = last.error or ("Game sent" if last.in_game else "Sent: no game running")
            self.last.setText(f"{last.at:%H:%M:%S}  {result}")
        self.last.setStyleSheet("color:#ff8a8a;" if channel and last and last.error else "")
        known = channel is not None and self._health_channel == channel
        self.relay.setText((self._health if known else "") or NONE)


def _health_text(entry: dict[str, Any] | None) -> str:
    if entry is None:
        return "Nothing received for this channel yet"
    age = f"last received {entry.get('ageSeconds')} s ago"
    return f"Not receiving, {age}" if entry.get("stale") else f"Receiving, {age}"
