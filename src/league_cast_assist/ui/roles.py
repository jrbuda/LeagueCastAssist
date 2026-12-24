"""Caster / producer roles: which parts of the app each one sees."""

from __future__ import annotations

from typing import Literal

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

Role = Literal["caster", "producer", "both"]

ROLE_LABELS: dict[str, str] = {
    "caster": "Caster: I talk over the match (Match, Telestrator)",
    "producer": "Producer: I run the stream (Music, Telestrator, Control)",
    "both": "Both: show me every tab",
}


def shows_match(role: Role | None) -> bool:
    return role != "producer"


def shows_music(role: Role | None) -> bool:
    return role != "caster"


def shows_hub(role: Role | None) -> bool:
    return role in ("producer", "both")


class RoleButtons(QWidget):
    """Three radio buttons, shared by the first-run prompt and Settings."""

    role_changed = Signal()

    def __init__(self, role: Role | None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._buttons: dict[str, QRadioButton] = {}
        for key, label in ROLE_LABELS.items():
            button = QRadioButton(label)
            button.setChecked(key == (role or "both"))
            layout.addWidget(button)
            self._buttons[key] = button
            button.toggled.connect(lambda on: self.role_changed.emit() if on else None)

    def role(self) -> Role:
        for key, button in self._buttons.items():
            if button.isChecked():
                return key  # type: ignore[return-value]
        return "both"


class RoleDialog(QDialog):
    def __init__(self, role: Role | None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("How will you use LeagueCastAssist?")
        layout = QVBoxLayout(self)
        prompt = QLabel(
            "This only changes which tabs you see. "
            "You can change it any time in Settings → Interface."
        )
        prompt.setWordWrap(True)
        layout.addWidget(prompt)
        self._choices = RoleButtons(role, self)
        layout.addWidget(self._choices)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)

    def role(self) -> Role:
        return self._choices.role()
