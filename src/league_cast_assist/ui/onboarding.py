from __future__ import annotations

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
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


class LeaguePlaybackDialog(QDialog):
    """Asks once whether LCA may switch League's playback control on."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("One League setting")
        layout = QVBoxLayout(self)
        text = QLabel(
            "May LCA switch on a setting in League for you?\n\n"
            "Casters need it to press “Sync clock with producer”, which moves a spectator "
            "game to the moment the producer's game shows. League has it switched off.\n\n"
            "LCA changes one line (EnableReplayApi) in League's settings file and nothing "
            "else. Games you play stay the same. You can change this in Settings → Interface."
        )
        text.setWordWrap(True)
        text.setMinimumWidth(440)
        layout.addWidget(text)
        buttons = QDialogButtonBox()
        yes = buttons.addButton("Yes, switch it on", QDialogButtonBox.ButtonRole.AcceptRole)
        yes.setDefault(True)
        buttons.addButton("Not now", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
