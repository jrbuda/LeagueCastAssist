from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.config import AppSettings


class FirstLaunchDialog(QDialog):
    def __init__(self, settings: AppSettings, parent=None) -> None:  # noqa: ANN001
        super().__init__(parent)
        self.settings = settings.model_copy(deep=True)

        self.setWindowTitle("LeagueCastAssist Setup")

        layout = QVBoxLayout(self)
        prompt = QLabel(
            "LCA shows pictures of champions, abilities and items. Where should it get them? "
            "You can change this later in Settings."
        )
        prompt.setWordWrap(True)
        layout.addWidget(prompt)

        self._local = QRadioButton("Keep them on this PC: faster during a stream (recommended)")
        self._local.setChecked(self.settings.assets.mode == "local")
        layout.addWidget(self._local)

        self._remote = QRadioButton("Load them from the internet every time: uses no disk space")
        self._remote.setChecked(self.settings.assets.mode == "remote")
        layout.addWidget(self._remote)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self._accept)
        layout.addWidget(buttons)

    def _accept(self) -> None:
        self.settings.assets.mode = "local" if self._local.isChecked() else "remote"
        self.settings.first_launch_complete = True
        self.accept()


RIOT_REPLAY_API = "https://developer.riotgames.com/replay-apis.html"
LEAGUE_SETTING_DETAILS = f"""
<p><b>What it is:</b> Riot's own “Replay API”. It lets a program on this PC read and change
where a spectator game or replay is: jump to a time, pause, or run faster and slower. Other
League tools use it too. <a style="color:#7ab8ff"
href="{RIOT_REPLAY_API}">Riot's page about it</a></p>
<p><b>What LCA does with it:</b> only what “Sync clock with producer” needs, and only when you
press that button.</p>
<p><b>What changes:</b> the line <code>EnableReplayApi=1</code> in <code>Config\\game.cfg</code>
in your League folder. LCA checks it each time it starts. League reads it when a game opens, so
a game that is already open has to be opened again.</p>
<p><b>Is it safe?</b> League only answers programs on this PC, not the network or the internet.
It is for spectating and replays; it does not play the game for anyone.</p>
<p><b>If you say no:</b> everything else in LCA works. You only cannot sync your clock.</p>
<p><b>To undo it:</b> take the tick away in Settings → Interface, then set the line to
<code>EnableReplayApi=0</code>.</p>
"""


class LeaguePlaybackDialog(QDialog):
    """Asks once whether LCA may switch League's playback control on."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Let LCA sync your spectator game")
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QVBoxLayout.SizeConstraint.SetFixedSize)  # grows with the details
        text = QLabel(
            "May LCA switch on League's playback control (EnableReplayApi)?\n\n"
            "Casters need it for “Sync clock with producer”, which moves your spectator game "
            "to the moment the producer's game shows. League normally has it switched off.\n\n"
            "Games you play stay the same. You can change this later in Settings → Interface."
        )
        text.setWordWrap(True)
        text.setFixedWidth(480)
        layout.addWidget(text)

        self.more = QPushButton("What does this do?")
        self.more.setCheckable(True)
        self.more.setAutoDefault(False)
        layout.addWidget(self.more, 0, Qt.AlignmentFlag.AlignLeft)
        self.details = QLabel(LEAGUE_SETTING_DETAILS)
        self.details.setTextFormat(Qt.TextFormat.RichText)
        self.details.setWordWrap(True)
        self.details.setFixedWidth(480)
        self.details.setOpenExternalLinks(True)
        self.details.setVisible(False)
        self.more.toggled.connect(self.details.setVisible)
        layout.addWidget(self.details)

        buttons = QDialogButtonBox()
        yes = buttons.addButton("Yes, switch it on", QDialogButtonBox.ButtonRole.AcceptRole)
        yes.setDefault(True)
        buttons.addButton("Not now", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
