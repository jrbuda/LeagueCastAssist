"""The small texts that explain a page, the same way everywhere."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

# What has to happen before a greyed-out page works; it must not be overlooked.
TODO = "color:#f2d27a;"


def muted(text: str = "") -> QLabel:
    """One quiet line that says what something is for."""
    label = QLabel(text)
    label.setObjectName("Muted")
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label
