"""Invites a producer to sign in to the hub, once, when they pick the role."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from league_cast_assist.ui.hub_session import HubSession

BENEFITS = (
    "Claim a Twitch channel, so nobody else changes it while you produce",
    "Start, stop and mute the VoiceBots",
    "Run the stream overlay and AutoStream",
    "Show three players' screens at once",
)


class SignInPrompt(QDialog):
    def __init__(self, hub: HubSession, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hub = hub
        self.setWindowTitle("Sign in with Discord")
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        intro = QLabel("Sign in with your Discord account to control the stream from LCA:")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        benefits = QLabel("\n".join(f"•  {line}" for line in BENEFITS))
        benefits.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(benefits)
        note = QLabel(
            "What you can use depends on your roles in The Archives. Music needs one sign-in "
            "to download it, the Telestrator none. You can also sign in later on the Control tab."
        )
        note.setObjectName("Muted")
        note.setWordWrap(True)
        layout.addWidget(note)

        self._status = QLabel()
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self._skip = QPushButton("Skip for now")
        self._skip.clicked.connect(self.reject)
        buttons.addWidget(self._skip)
        self._sign_in = QPushButton("Sign in with Discord")
        self._sign_in.setDefault(True)
        self._sign_in.clicked.connect(hub.sign_in)
        buttons.addWidget(self._sign_in)
        layout.addLayout(buttons)

        hub.changed.connect(self._refresh)
        # Skipping or closing while the browser is open gives the sign-in up.
        self.finished.connect(hub.cancel_sign_in)
        self.finished.connect(lambda: hub.changed.disconnect(self._refresh))
        self._refresh()

    def _refresh(self) -> None:
        hub = self._hub
        if hub.signing_in:
            self._status.setText("Finish signing in in your browser…")
            self._sign_in.setText("Waiting for the browser…")
        else:
            self._status.setText(hub.error)
            self._sign_in.setText("Sign in with Discord")
        self._sign_in.setEnabled(not hub.busy)
        self._skip.setText("Cancel" if hub.signing_in else "Skip for now")
        if not hub.busy and hub.client.signed_in:
            self.accept()
