"""The machines that are off when nobody needs them, as a producer sees it (contract §11.6)."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.hub.claims import needs_machines

SERVER = "stream server"  # the orchestrator's machine; its address means nothing to a producer
STATE_TEXT = {
    "off": "off",
    "starting": "starting up",
    "on": "on",
    "stopping": "switching off",
    "updating": "updating",
    "failed": "does not start",
}
BEEP_EVERY = 30  # seconds
TEXT_WIDTH = 400


def date_text(epoch: float) -> str:
    when = datetime.fromtimestamp(epoch)
    return f"{when:%b} {when.day}"


def clock_text(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%I:%M %p").lstrip("0")


def machines(doc: dict[str, Any] | None) -> list[dict[str, Any]]:
    return list(((doc or {}).get("power") or {}).get("machines") or [])


def label(machine: dict[str, Any]) -> str:
    name = str(machine.get("name", ""))
    return SERVER if name.replace(".", "").isdigit() else name


def and_list(found: list[str]) -> str:
    return found[0] if len(found) == 1 else f"{', '.join(found[:-1])} and {found[-1]}"


def claim_status(doc: dict[str, Any] | None, resources: Iterable[str]) -> tuple[str, bool]:
    """What the holder should know about the machines of the claim, and whether it is bad news."""
    held = [r for r in resources if needs_machines(r)]
    if not held:
        return "", False
    nodes = {r.split(":", 1)[1] for r in held if r.startswith("pov-node:")}
    by_state: dict[str, list[str]] = {}
    for machine in machines(doc):
        name = label(machine)
        if name == SERVER or name in nodes:
            by_state.setdefault(str(machine.get("state")), []).append(name)
    lines = []
    if failed := by_state.get("failed"):
        lines.append(
            f"Does not start: {and_list(failed)}. LCA keeps trying while you hold the claim. "
            "If it stays like this, somebody has to look at the machine."
        )
    if starting := by_state.get("starting"):
        lines.append(f"Starting up: {and_list(starting)}. This takes a few minutes.")
    if updating := by_state.get("updating"):
        lines.append(
            f"Finishing an update: {and_list(updating)}. This can take a while. "
            "Nothing else is updated while you hold the claim."
        )
    if stopping := by_state.get("stopping"):
        lines.append(f"Switching off: {and_list(stopping)}. It starts again right after that.")
    return "\n".join(lines), bool(failed)


def overview(doc: dict[str, Any] | None) -> str:
    """Every machine, for the Admin page."""
    lines = []
    for machine in machines(doc):
        text = f"{label(machine)}: {STATE_TEXT.get(str(machine.get('state')), 'unknown')}"
        if machine.get("off_at"):
            text += f", switches off at {clock_text(machine['off_at'])}"
        if machine.get("updated_at"):
            text += f". Last updated {date_text(machine['updated_at'])}"
        if machine.get("update_error"):
            text += f"\n    The newest update did not work: {machine['update_error']}"
        lines.append(text)
    return "\n".join(lines) or "The hub does not switch the machines on and off."


class StillHereDialog(QDialog):
    """Asks "Still using the nodes?", in front of everything, with a sound, until it is answered."""

    answered = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("League Cast Assist")
        # No close button: closing it without an answer would lose the nodes by accident.
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.CustomizeWindowHint
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.now: Callable[[], float] = time.time
        self.beep: Callable[[], object] = QApplication.beep
        self.answer_by: float | None = None
        self._beeped = -math.inf

        layout = QVBoxLayout(self)
        title = QLabel("Are you still using the nodes?")
        title.setStyleSheet("font-size:18px;font-weight:bold;")
        layout.addWidget(title)
        self.text = QLabel()
        self.text.setTextFormat(Qt.TextFormat.PlainText)
        self.text.setWordWrap(True)
        self.text.setFixedWidth(TEXT_WIDTH)
        layout.addWidget(self.text)
        row = QHBoxLayout()
        self.yes = QPushButton("Yes, keep them on")
        self.yes.setDefault(True)
        self.yes.clicked.connect(lambda: self.answered.emit(True))
        self.no = QPushButton("No, release them")
        self.no.setAutoDefault(False)
        self.no.clicked.connect(lambda: self.answered.emit(False))
        row.addWidget(self.yes)
        row.addWidget(self.no)
        layout.addLayout(row)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self.tick)

    def ask(self, answer_by: float | None) -> None:
        """Shows the question until that time; ``None`` takes it away."""
        if answer_by == self.answer_by:
            return
        self.answer_by = answer_by
        if answer_by is None:
            self._timer.stop()
            self.hide()
            return
        self._beeped = -math.inf
        self._timer.start()
        self.show()
        self.raise_()
        self.tick()

    def tick(self) -> None:
        if self.answer_by is None:
            return
        now = self.now()
        left = max(0, math.ceil(self.answer_by - now))
        self.text.setText(
            "There has been no game and no stream for an hour. Without an answer they are "
            f"released in {left // 60}:{left % 60:02d} and switched off later. "
            "The rest of your claim stays."
        )
        # A window does not grow by itself for text that wraps.
        self.text.setFixedHeight(self.text.heightForWidth(TEXT_WIDTH))
        if left and now - self._beeped >= BEEP_EVERY:
            self._beeped = now
            self.beep()
            QApplication.alert(self)

    def reject(self) -> None:
        """Esc is not an answer."""
