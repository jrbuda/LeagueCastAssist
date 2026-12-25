"""How the three-lane view gets into OBS, step by step, with pictures of the places to click."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.threeview.server import PAGES_DIR


class ObsHelpDialog(QDialog):
    """Stays open next to OBS while the producer follows it, so it is not modal."""

    def __init__(self, parent: QWidget | None, copy: Callable[[], object]) -> None:
        super().__init__(parent)
        self.setWindowTitle("Show the view in OBS")
        self.setFixedWidth(690)
        self._layout = layout = QVBoxLayout(self)
        layout.setSpacing(10)

        self._title("Set it up once")
        first = QHBoxLayout()
        first.addWidget(QLabel("1.  Copy the address:"))
        self.copy = QPushButton("Copy OBS address")
        self.copy.clicked.connect(lambda _checked=False: (copy(), self.copy.setText("Copied")))
        first.addWidget(self.copy)
        first.addStretch(1)
        layout.addLayout(first)
        layout.addWidget(
            self._label("2.  In OBS, under Sources, click +. Choose Browser, then click OK.")
        )
        self._picture("obs-add-source.png", "The Sources list in OBS, with + at the bottom left")
        layout.addWidget(
            self._label("3.  Paste the address into URL. Set Width to 1920 and Height to 1080.")
        )
        layout.addWidget(self._label("4.  Click OK. OBS remembers it for next time."))

        self._title("No picture?")
        layout.addWidget(
            self._label("1.  Press Start picture in LeagueCastAssist and wait half a minute.")
        )
        layout.addWidget(
            self._label("2.  Click the source in OBS, then click Refresh below the big picture.")
        )
        self._picture("obs-refresh.png", "The bar below the preview in OBS, with Refresh on it")
        hint = self._label("No such bar? In OBS, open the View menu and click Source Toolbar.")
        hint.setObjectName("Muted")
        layout.addWidget(hint)

        close = QPushButton("Close")
        close.clicked.connect(self.close)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(close)
        layout.addLayout(row)

    def showEvent(self, event) -> None:  # noqa: ANN001, N802
        self.copy.setText("Copy OBS address")
        super().showEvent(event)

    def _title(self, text: str) -> None:
        title = self._label(text)
        title.setObjectName("SectionTitle")
        self._layout.addWidget(title)

    def _picture(self, name: str, says: str) -> None:
        picture = QLabel()
        picture.setPixmap(QPixmap(str(PAGES_DIR / name)))
        picture.setAccessibleName(says)
        picture.setContentsMargins(24, 0, 0, 0)
        self._layout.addWidget(picture)

    @staticmethod
    def _label(text: str) -> QLabel:
        label = QLabel(text)
        label.setWordWrap(True)
        return label
