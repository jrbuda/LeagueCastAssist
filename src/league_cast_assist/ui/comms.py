"""Room messaging widgets.

Three surfaces, one conversation:

``CommsPanel``
    The read/send view embedded in the app and in the drawing overlay. It keeps
    the last messages in a scrollback and lets the user send to the whole room
    or to one named peer.

``CommsWindow``
    The same panel in a standalone, always-on-top window for a producer on a
    second monitor -- the "separate text window" option.

``MessagePopup``
    A Discord-style corner card that appears over the window being watched. Its
    Windows display-affinity flag keeps it out of OBS/display captures by
    default, so prod notes cannot leak on air.

The widgets never touch the network. They show one ``RoomChat``, which the page
feeds from its room link.

"Seen" must mean that somebody looked: the conversation was open in the window in
front, or the pointer was on the popup or the conversation. A popup that came and went
unnoticed is only "delivered".
"""

from __future__ import annotations

import ctypes
import logging
import sys
from datetime import datetime
from typing import Any

from PySide6.QtCore import QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QGuiApplication, QMouseEvent
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.ui.room_chat import MAX_MESSAGES, RoomChat

LOGGER = logging.getLogger(__name__)

MAX_POPUP_MESSAGES = 3
POPUP_WIDTH = 360
POPUP_MARGIN = 16
WDA_EXCLUDEFROMCAPTURE = 0x11
WDA_NONE = 0x0

DISPLAY_MODES = (
    ("corner", "Corner popup (like Discord)"),
    ("window", "Detached message window"),
    ("both", "Corner popup + window"),
    ("panel", "Only in the app / overlay panel"),
)

POPUP_CORNERS = (
    ("top-right", "Top right"),
    ("top-left", "Top left"),
    ("bottom-right", "Bottom right"),
    ("bottom-left", "Bottom left"),
)

DISPLAY_MODE_HELP = {
    "corner": (
        "A short card in the corner of the drawing overlay when one is open, "
        "otherwise the app window. It fades on its own and is hidden from OBS "
        "capture when that option is on."
    ),
    "window": (
        "A small always-on-top window with the conversation history and a reply "
        "box. Useful when producing from a second monitor."
    ),
    "both": "The corner card for a glance, plus the window for history and replies.",
    "panel": (
        "No popup: messages collect in the Messages tab and the overlay's "
        "Messages button without interrupting the game."
    ),
}

ACCENTS = ("#5fa8ff", "#65d38d", "#f2d27a", "#ff8b8b", "#c69bff", "#5fd3d3")


def _plain(text: str) -> QLabel:
    """What somebody else typed. Qt would show markup, and load the files and shares it names."""
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def _accent(name: str) -> str:
    if not name:
        return ACCENTS[0]
    return ACCENTS[sum(ord(character) for character in name) % len(ACCENTS)]


def _clock(value: Any) -> str:
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return ""
    if timestamp <= 0:
        return ""
    return datetime.fromtimestamp(timestamp).strftime("%H:%M")


def _message_target(message: dict[str, Any]) -> str:
    return str(message.get("to") or "")


def popup_rect(
    target: QRect, size: QSize, corner: str = "top-right", margin: int = POPUP_MARGIN
) -> QRect:
    """Where a corner card sits inside ``target``, clamped to stay visible."""
    width = min(size.width(), max(1, target.width() - 2 * margin))
    height = min(size.height(), max(1, target.height() - 2 * margin))

    if corner.endswith("left"):
        x = target.left() + margin
    else:
        x = target.right() - width - margin + 1

    if corner.startswith("bottom"):
        y = target.bottom() - height - margin + 1
    else:
        y = target.top() + margin

    x = max(target.left() + margin, min(x, target.right() - width - margin + 1))
    y = max(target.top() + margin, min(y, target.bottom() - height - margin + 1))
    return QRect(x, y, width, height)


def apply_capture_exclusion(widget: QWidget, enabled: bool) -> bool:
    """Hide ``widget`` from screen captures on Windows, when allowed.

    The old OBS-beating trick: ``SetWindowDisplayAffinity`` with
    ``WDA_EXCLUDEFROMCAPTURE`` keeps the window on the monitor but out of
    captures. It needs Windows 10 2004+ and fails harmlessly on anything else,
    which is why the caller can safely ignore the return value.
    """
    if sys.platform != "win32":
        return False

    try:
        user32 = ctypes.windll.user32
        user32.SetWindowDisplayAffinity.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        user32.SetWindowDisplayAffinity.restype = ctypes.c_bool
        return bool(
            user32.SetWindowDisplayAffinity(
                ctypes.c_void_p(int(widget.winId())),
                WDA_EXCLUDEFROMCAPTURE if enabled else WDA_NONE,
            )
        )
    except (AttributeError, OSError, ValueError):
        LOGGER.debug("Windows cannot exclude this window from capture", exc_info=True)
        return False


class CommsPanel(QWidget):
    """Scrollback, recipient picker and composer for one room."""

    def __init__(self, chat: RoomChat, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CommsPanel")
        self.chat = chat
        self._sent = ""  # typed here, not in another window
        self._cards: list[tuple[QWidget, QLabel, dict[str, Any]]] = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self._feed = QScrollArea()
        self._feed.setObjectName("CommsFeed")
        self._feed.setWidgetResizable(True)
        self._feed.setFrameShape(QFrame.Shape.NoFrame)
        self._feed.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._feed_body = QWidget()
        self._feed_body.setObjectName("CommsFeedBody")
        self._feed_layout = QVBoxLayout(self._feed_body)
        self._feed_layout.setContentsMargins(8, 8, 8, 8)
        self._feed_layout.setSpacing(8)
        self._feed_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._feed_layout.addStretch(1)
        self._feed.setWidget(self._feed_body)
        layout.addWidget(self._feed, 1)

        compose = QFrame()
        compose.setObjectName("CommsCompose")
        compose_layout = QVBoxLayout(compose)
        compose_layout.setContentsMargins(10, 8, 10, 8)
        compose_layout.setSpacing(6)

        destination = QHBoxLayout()
        destination.setSpacing(6)
        self._identity = QLabel("Not connected")
        self._identity.setObjectName("CommsMeta")
        destination.addWidget(self._identity, 1)
        destination.addWidget(QLabel("To"))
        self._target = QComboBox()
        self._target.setObjectName("CommsTarget")
        self._target.setMinimumWidth(150)
        self._target.addItem("Everyone", "")
        destination.addWidget(self._target)
        compose_layout.addLayout(destination)

        entry = QHBoxLayout()
        entry.setSpacing(6)
        self._input = QLineEdit()
        self._input.setObjectName("CommsInput")
        self._input.setPlaceholderText("Message the room…  (Enter sends)")
        self._input.setMaxLength(500)
        self._input.returnPressed.connect(self._submit)
        entry.addWidget(self._input, 1)
        self._send = QPushButton("Send")
        self._send.setObjectName("CommsSend")
        self._send.clicked.connect(self._submit)
        entry.addWidget(self._send)
        compose_layout.addLayout(entry)

        layout.addWidget(compose)
        self.setStyleSheet(_PANEL_STYLESHEET)
        self._empty_card = self._make_empty_card()
        self._feed_layout.insertWidget(0, self._empty_card)

        for message in chat.messages:
            self._append_card(message)
        chat.added.connect(self._append_card)
        chat.cleared.connect(self._clear)
        chat.changed.connect(self._refresh)
        chat.receipt_changed.connect(self._show_receipt)
        chat.failed.connect(self._show_failure)
        chat.added.connect(self._look)
        application = QGuiApplication.instance()
        if application is not None:
            application.focusWindowChanged.connect(self._look)
        self._refresh()

    # ── feed ───────────────────────────────────────────────────────────────
    def _clear(self) -> None:
        for card, _receipt, _message in self._cards:
            self._drop(card)
        self._cards.clear()
        self._empty_card.setVisible(True)

    @staticmethod
    def _drop(card: QWidget) -> None:
        card.hide()
        card.setParent(None)
        card.deleteLater()

    @property
    def message_count(self) -> int:
        return len(self._cards)

    def _look(self, *_args: object) -> None:
        """Whoever has the conversation in front of them has seen it."""
        if self.isVisible() and self.window().isActiveWindow():
            self.chat.mark_seen()

    def showEvent(self, event) -> None:  # noqa: ANN001, N802
        super().showEvent(event)
        self._scroll_to_bottom()
        self._look()

    def enterEvent(self, event) -> None:  # noqa: ANN001, N802
        super().enterEvent(event)
        self.chat.mark_seen()

    def _make_empty_card(self) -> QLabel:
        empty = QLabel(
            "No messages yet.\nA note to the room shows up here and on the other screen."
        )
        empty.setObjectName("CommsEmpty")
        empty.setWordWrap(True)
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        return empty

    def _append_card(self, message: dict[str, Any]) -> None:
        scrollbar = self._feed.verticalScrollBar()
        was_at_bottom = scrollbar.value() >= scrollbar.maximum() - 24
        self._empty_card.setVisible(False)
        sender = str(message.get("sender") or "room")
        own = self.chat.is_own(message)

        card = QFrame()
        card.setObjectName("CommsMessageOwn" if own else "CommsMessage")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(9, 7, 9, 7)
        card_layout.setSpacing(3)

        meta = QHBoxLayout()
        meta.setSpacing(6)
        name = _plain(sender)
        name.setObjectName("CommsSender")
        name.setStyleSheet(f"color: {_accent(sender)};")
        meta.addWidget(name)
        target = _message_target(message)
        if target:
            target_label = _plain(f"→ {target}")
            target_label.setObjectName("CommsTargetMessage")
            meta.addWidget(target_label)
        meta.addStretch(1)
        clock = QLabel(_clock(message.get("at")))
        clock.setObjectName("CommsTime")
        meta.addWidget(clock)
        meta_widget = QWidget()
        meta_widget.setObjectName("CommsMetaRow")
        meta_widget.setLayout(meta)
        card_layout.addWidget(meta_widget)

        text = _plain(str(message.get("text") or ""))
        text.setObjectName("CommsText")
        text.setWordWrap(True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        card_layout.addWidget(text)

        receipt = _plain(self.chat.receipt_text(message))
        receipt.setObjectName("CommsReceipt")
        receipt.setAlignment(Qt.AlignmentFlag.AlignRight)
        receipt.setWordWrap(True)
        receipt.setVisible(bool(receipt.text()))
        card_layout.addWidget(receipt)

        self._feed_layout.insertWidget(self._feed_layout.count() - 1, card)
        self._cards.append((card, receipt, message))
        if len(self._cards) > MAX_MESSAGES:
            self._drop(self._cards.pop(0)[0])
        if was_at_bottom:
            self._scroll_to_bottom()

    def _scroll_to_bottom(self) -> None:
        bar = self._feed.verticalScrollBar()
        QTimer.singleShot(0, lambda: bar.setValue(bar.maximum()))

    def _show_receipt(self, message_id: object) -> None:
        for _card, label, message in self._cards:
            if message.get("id") == message_id:
                label.setText(self.chat.receipt_text(message))
                label.setVisible(bool(label.text()))

    # ── people ─────────────────────────────────────────────────────────────
    def _refresh(self) -> None:
        """Connection, own name or the people in the room changed."""
        chat = self.chat
        selected = self._target.currentData() or ""
        self._target.blockSignals(True)
        self._target.clear()
        self._target.addItem("Everyone", "")
        for peer in sorted(
            chat.peers, key=lambda item: (str(item.get("role") or ""), item["name"])
        ):
            if peer["name"] != chat.name:
                role = peer.get("role") or "peer"
                self._target.addItem(f"{peer['name']} · {role}", peer["name"])
        index = self._target.findData(selected)
        if selected and index < 0:
            # Never let a private message go to everyone because its reader left.
            self._target.addItem(f"{selected} · left the room", selected)
            index = self._target.count() - 1
        self._target.setCurrentIndex(max(index, 0))
        self._target.blockSignals(False)

        for card, _receipt, message in self._cards:
            name = "CommsMessageOwn" if chat.is_own(message) else "CommsMessage"
            if card.objectName() != name:
                card.setObjectName(name)
                card.style().unpolish(card)
                card.style().polish(card)
        for widget in (self._input, self._target, self._send):
            widget.setEnabled(chat.connected)
        self._identity.setText(
            f"You are {chat.name or 'in the room'}" if chat.connected else "Not connected"
        )

    def _show_failure(self, detail: str, text: str) -> None:
        self._identity.setText(detail)
        if text and self._sent == text and not self._input.text():
            self._input.setText(text)

    # ── actions ────────────────────────────────────────────────────────────
    def focus_composer(self) -> None:
        self._input.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _submit(self) -> None:
        text = self._input.text().strip()
        if not text or not self._send.isEnabled():
            return
        self._sent = text
        self._input.clear()
        self.chat.send(text, str(self._target.currentData() or ""))
        self._input.setFocus()


_PANEL_STYLESHEET = """
QScrollArea#CommsFeed, QWidget#CommsFeedBody {
    background: #141821;
    border: none;
}
QFrame#CommsMessage {
    background: #1c222d;
    border: 1px solid #283040;
    border-radius: 7px;
}
QFrame#CommsMessageOwn {
    background: #1b2a3d;
    border: 1px solid #2d4460;
    border-radius: 7px;
}
QWidget#CommsMetaRow { background: transparent; }
QLabel#CommsSender {
    font-family: 'Segoe UI', Arial, sans-serif;
    font-size: 13px;
    font-weight: 700;
}
QLabel#CommsTime, QLabel#CommsTargetMessage {
    color: #7f8b9d;
    font-family: 'Segoe UI', Arial, sans-serif;
    font-size: 10px;
}
QLabel#CommsTargetMessage { color: #f2d27a; }
QLabel#CommsReceipt {
    color: #7f8b9d;
    font-family: 'Segoe UI', Arial, sans-serif;
    font-size: 10px;
}
QLabel#CommsText {
    color: #e6eaf2;
    font-family: 'Segoe UI', Arial, sans-serif;
    font-size: 13px;
}
QLabel#CommsEmpty {
    color: #8a93a3;
    font-family: 'Segoe UI', Arial, sans-serif;
    font-size: 12px;
    padding: 24px;
}
QFrame#CommsCompose {
    background: #171b24;
    border: 1px solid #2c3443;
    border-radius: 8px;
}
QLabel#CommsMeta { color: #9aa4b2; }
QComboBox#CommsTarget, QLineEdit#CommsInput {
    background: #1c222d;
    color: #e6eaf2;
    border: 1px solid #394252;
    border-radius: 5px;
    padding: 5px 7px;
}
QPushButton#CommsSend {
    background: #33445b;
    color: #e6eaf2;
    border: 1px solid #46607f;
    border-radius: 5px;
    padding: 6px 14px;
    font-weight: 600;
}
QPushButton#CommsSend:hover { background: #3d5270; }
QPushButton#CommsSend:disabled { color: #6f7b8d; background: #232a35; }
"""


class CommsWindow(QWidget):
    """Standalone always-on-top conversation window."""

    closed = Signal()

    def __init__(self, chat: RoomChat, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Window | Qt.WindowType.WindowStaysOnTopHint)
        # Closing LCA must not wait for this window.
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setObjectName("CommsWindow")
        self.setWindowTitle("LeagueCastAssist messages")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.resize(430, 560)
        self._capture_hidden = True
        self._allow_close = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Room messages")
        title.setObjectName("CommsTitle")
        header.addWidget(title)
        header.addStretch(1)
        self._always_on_top = QPushButton("Always on top")
        self._always_on_top.setCheckable(True)
        self._always_on_top.setChecked(True)
        self._always_on_top.setToolTip(
            "Keep this window above the game so a reply is always one click away."
        )
        self._always_on_top.toggled.connect(self._set_always_on_top)
        header.addWidget(self._always_on_top)
        layout.addLayout(header)

        self.panel = CommsPanel(chat, self)
        layout.addWidget(self.panel, 1)

    def open(self, *, activate: bool = True) -> None:  # noqa: A003 - Qt naming
        if not self.isVisible():
            self.show()
        self.raise_()
        if activate:
            self.activateWindow()
            self.panel.focus_composer()

    def set_capture_hidden(self, enabled: bool) -> None:
        self._capture_hidden = enabled
        if self.isVisible():
            apply_capture_exclusion(self, enabled)

    def showEvent(self, event) -> None:  # noqa: ANN001, N802
        super().showEvent(event)
        apply_capture_exclusion(self, self._capture_hidden)

    def _set_always_on_top(self, enabled: bool) -> None:
        visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, enabled)
        if visible:
            self.show()

    def force_close(self) -> None:
        self._allow_close = True
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._allow_close:
            event.accept()
            super().closeEvent(event)
            return
        # Closing is a hide: the conversation is still in the page and the next
        # message should be able to bring the window back without rebuilding it.
        self.hide()
        event.ignore()
        self.closed.emit()


class MessagePopup(QWidget):
    """Discord-style corner card for one to three recent messages."""

    activated = Signal()
    looked_at = Signal(list)  # the messages it showed

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setObjectName("MessagePopup")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFixedWidth(POPUP_WIDTH)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._card = QFrame()
        self._card.setObjectName("MessagePopupCard")
        outer.addWidget(self._card)
        self._rows = QVBoxLayout(self._card)
        self._rows.setContentsMargins(12, 10, 12, 10)
        self._rows.setSpacing(7)

        self._messages: list[dict[str, Any]] = []
        self._target = QRect()
        self._corner = "top-right"
        self._capture_hidden = True
        self._seconds = 8
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self._hovered = False

        self.setStyleSheet(
            "QFrame#MessagePopupCard {"
            " background: rgba(16, 19, 25, 236);"
            " border: 1px solid #394252; border-radius: 10px; }"
            " QLabel#MessageSender { font-family: 'Segoe UI'; font-size: 12px;"
            " font-weight: 700; }"
            " QLabel#MessageMeta { color: #8a93a3; font-family: 'Segoe UI';"
            " font-size: 10px; }"
            " QLabel#MessageText { color: #e6eaf2; font-family: 'Segoe UI';"
            " font-size: 13px; }"
            " QLabel#MessageHint { color: #6f7b8d; font-family: 'Segoe UI';"
            " font-size: 10px; }"
        )

    def push(
        self,
        message: dict[str, Any],
        *,
        target: QRect,
        corner: str = "top-right",
        seconds: int = 8,
        capture_hidden: bool = True,
    ) -> None:
        self._target = target
        self._corner = corner
        self._seconds = max(3, int(seconds))
        self._capture_hidden = capture_hidden
        if not self.isVisible():
            self._messages.clear()
        self._messages.append(message)
        del self._messages[:-MAX_POPUP_MESSAGES]
        self._render()
        self._reposition()
        self.show()
        self.raise_()
        apply_capture_exclusion(self, capture_hidden)
        if self._hovered:
            self.looked_at.emit(list(self._messages))
        else:
            self._timer.start(self._seconds * 1000)

    def set_capture_hidden(self, enabled: bool) -> None:
        self._capture_hidden = enabled
        if self.isVisible():
            apply_capture_exclusion(self, enabled)

    def _render(self) -> None:
        while self._rows.count():
            item = self._rows.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

        for message in self._messages:
            sender = str(message.get("sender") or "room")
            meta_parts = []
            target = _message_target(message)
            if target:
                meta_parts.append(f"→ {target}")
            clock = _clock(message.get("at"))
            if clock:
                meta_parts.append(clock)

            top = QHBoxLayout()
            top.setSpacing(6)
            name = _plain(sender)
            name.setObjectName("MessageSender")
            name.setStyleSheet(f"color: {_accent(sender)};")
            top.addWidget(name)
            meta = _plain("  ·  ".join(meta_parts))
            meta.setObjectName("MessageMeta")
            top.addWidget(meta, 1)
            top_widget = QWidget()
            top_widget.setLayout(top)
            top_widget.setStyleSheet("background: transparent;")
            self._rows.addWidget(top_widget)

            text = _plain(str(message.get("text") or ""))
            text.setObjectName("MessageText")
            text.setWordWrap(True)
            text.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
            self._rows.addWidget(text)

        hint = QLabel("Point at it: the sender sees you read it  ·  Click to reply")
        hint.setObjectName("MessageHint")
        self._rows.addWidget(hint)
        self.adjustSize()

    def _reposition(self) -> None:
        if self._target.isNull():
            return
        self.setGeometry(
            popup_rect(self._target, self.size(), self._corner, POPUP_MARGIN)
        )

    def enterEvent(self, event) -> None:  # noqa: ANN001, N802
        self._hovered = True
        self._timer.stop()
        self.looked_at.emit(list(self._messages))
        super().enterEvent(event)

    def hideEvent(self, event) -> None:  # noqa: ANN001, N802
        self._hovered = False  # the pointer does not "leave" a window that is gone
        super().hideEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: ANN001, N802
        self._hovered = False
        if self.isVisible():
            self._timer.start(self._seconds * 1000)
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.looked_at.emit(list(self._messages))
            self.activated.emit()
            self.hide()
            event.accept()
            return
        super().mousePressEvent(event)

    def showEvent(self, event) -> None:  # noqa: ANN001, N802
        super().showEvent(event)
        apply_capture_exclusion(self, self._capture_hidden)
