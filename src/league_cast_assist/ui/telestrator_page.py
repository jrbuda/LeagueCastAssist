"""Shared drawing (telestrator) page.

Two audiences, two shapes: a commentator needs a code and a big Start button, a
producer needs the room plumbing and the capture links. The page is split by
role so neither has to read past the thing they came for, and everything a
non-technical user should never touch (relay port, attach-to-window lists) is
folded behind one "Advanced" toggle.
"""

from __future__ import annotations

import logging
import secrets
import time
from collections import deque
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from PySide6.QtCore import QRect, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.config import AppSettings, save_settings
from league_cast_assist.data.room_match import RoomMatch
from league_cast_assist.telestrator import ControlLink
from league_cast_assist.telestrator.protocol import (
    MAX_LAYERS,
    MAX_PASSWORD_LENGTH,
    MAX_ROOM_CODE,
    normalise_room,
)
from league_cast_assist.ui.comms import (
    DISPLAY_MODE_HELP,
    DISPLAY_MODES,
    CommsPanel,
    CommsWindow,
    MessagePopup,
)

LOGGER = logging.getLogger(__name__)

CONTROL_URL_HINT = (
    "Hide or clear a commentator from any browser. It cannot draw; it does not "
    "feed OBS. Only useful when a second person is helping produce."
)
OVERLAY_URL_HINT = (
    "Paste into an OBS Browser Source with the same width and height as your OBS canvas "
    "(1920x1080 for most), and let it cover the whole canvas. Otherwise drawings are off."
)
HOSTED_RELAY_URL = "wss://lca.budaslounge.com/telestrator/ws"

# A word to recognise the room by, and eight letters and digits that nobody can guess.
# None of them look alike.
CODE_LETTERS = "abcdefghjkmnpqrstuvwxyz23456789"
ROOM_WORDS = (
    "amber",
    "basil",
    "cedar",
    "delta",
    "ember",
    "frost",
    "gamma",
    "hazel",
    "ivory",
    "jade",
    "kite",
    "lunar",
    "maple",
    "navy",
    "onyx",
    "pearl",
)

STATUS_IDLE = "color: #9aa4b2; font-weight: 600;"
STATUS_OK = "color: #65d38d; font-weight: 600;"
STATUS_WARN = "color: #e6a45e; font-weight: 600;"


def _muted(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color: #9aa4b2; font-size: 12px;")
    return label


def _step(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    return label


def window_rank(title: str) -> tuple[int, str]:
    """Sort key: League first, then Discord, then everything else."""
    folded = title.casefold()
    if "league" in folded:
        group = 0
    elif "discord" in folded:
        group = 1
    else:
        group = 2
    return group, folded


def order_windows(titles: list[str]) -> list[str]:
    return sorted(titles, key=window_rank)


class _WindowPickerDialog(QDialog):
    """Pick the window to draw on, with the League window at the top."""

    def __init__(
        self, windows: list[tuple[int, str]], parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Draw on which window?")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.resize(560, 420)
        self.title = ""
        self.handle: int | None = None
        # The handle is what actually gets attached to; the title is only shown.
        self._all = sorted(windows, key=lambda item: window_rank(item[1]))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)

        layout.addWidget(
            _step(
                "Pick the window that shows your producer's picture, usually the Discord "
                "stream popout. On your own League game, drawings only match while your "
                "camera shows the same as your producer's."
            )
        )

        self._search = QLineEdit()
        self._search.setPlaceholderText("Type to search, e.g. League")
        self._search.textChanged.connect(self._filter)
        layout.addWidget(self._search)

        self._list = QListWidget()
        self._list.itemDoubleClicked.connect(lambda _item: self.accept())
        layout.addWidget(self._list, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        start = QPushButton("Start drawing")
        start.setDefault(True)
        start.clicked.connect(self.accept)
        buttons.addWidget(start)
        layout.addLayout(buttons)

        self._fill(self._all)

    def _fill(self, windows: list[tuple[int, str]]) -> None:
        self._list.clear()
        for hwnd, title in windows:
            item = QListWidgetItem(title)
            item.setData(Qt.ItemDataRole.UserRole, hwnd)
            self._list.addItem(item)
        if self._list.count():
            self._list.setCurrentRow(0)

    def _filter(self, text: str) -> None:
        needle = text.strip().casefold()
        if not needle:
            self._fill(self._all)
            return
        self._fill(
            [(hwnd, title) for hwnd, title in self._all if needle in title.casefold()]
        )

    def accept(self) -> None:
        item = self._list.currentItem()
        self.title = item.text() if item is not None else ""
        self.handle = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if self.title:
            super().accept()


SHARE_EVERY_MS = 500  # looks for news; the game is asked every two seconds


class TelestratorPage(QWidget):
    page_title = "Telestrator"

    def __init__(self, settings: AppSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Telestrator")

        self._settings = settings
        self._link: ControlLink | None = None
        self._overlay = None
        self._publisher = None
        self._layers: dict[str, dict] = {}
        self._joined = False
        self._messages: list[dict] = []
        self._message_ids: set[object] = set()
        self._peers: list[dict] = []
        self._unread = 0
        self._self_name = ""
        self._comms_window: CommsWindow | None = None
        self._popup: MessagePopup | None = None

        # Worker-thread callbacks land in this queue; a UI-thread timer drains
        # it. Nothing touches a Qt object off-thread.
        self._events: deque[tuple[str, object]] = deque(maxlen=1000)
        self._poll = QTimer(self)
        self._poll.setInterval(50)
        self._poll.timeout.connect(self._drain_events)
        self._poll.start()

        # Match sharing; the main window hands over where the match comes from.
        self._room_match = RoomMatch()
        self._own_match: Callable[[], tuple[float, dict[str, Any]] | None] = lambda: None
        self._team_names: Callable[[], dict[str, str]] = dict
        self._last_shared: dict[str, Any] | None = None

        self._build()
        self._refresh_links()
        self._share_timer = QTimer(self)
        self._share_timer.setInterval(SHARE_EVERY_MS)
        self._share_timer.timeout.connect(self._share_match)
        self._share_timer.start()

        if normalise_room(self._settings.telestrator.room_code):
            self._set_status("Not joined — press Join room.", STATUS_IDLE)
        else:
            self._set_status("Casters: enter the code from your producer.", STATUS_IDLE)

    # ── construction ───────────────────────────────────────────────────────
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        header = QHBoxLayout()
        title = QLabel("Shared drawing")
        title.setStyleSheet("font-size: 20px; font-weight: 600;")
        header.addWidget(title)
        header.addWidget(_muted("Casters draw on the game, and viewers see it on the stream."), 1)
        self._status_label = QLabel()
        header.addWidget(self._status_label)
        root.addLayout(header)

        root.addLayout(self._join_row())
        root.addWidget(self._build_roles(), 1)

    def _join_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.addWidget(QLabel("Room code"))

        self._room_edit = QLineEdit(self._settings.telestrator.room_code)
        self._room_edit.setPlaceholderText("e.g. friday-night")
        self._room_edit.setMaxLength(MAX_ROOM_CODE)
        self._room_edit.editingFinished.connect(self._on_room_changed)
        self._room_edit.returnPressed.connect(self._join)
        row.addWidget(self._room_edit, 2)

        row.addWidget(QLabel("Password"))
        self._password_edit = QLineEdit(self._settings.telestrator.room_password)
        self._password_edit.setPlaceholderText("only if the host set one")
        self._password_edit.setMaxLength(MAX_PASSWORD_LENGTH)
        self._password_edit.editingFinished.connect(self._on_password_changed)
        row.addWidget(self._password_edit, 1)

        self._join_button = QPushButton("Join room")
        self._join_button.setDefault(True)
        self._join_button.clicked.connect(self._join)
        row.addWidget(self._join_button)

        self._leave_button = QPushButton("Leave")
        self._leave_button.setEnabled(False)
        self._leave_button.clicked.connect(self._leave)
        row.addWidget(self._leave_button)
        return row

    def _build_roles(self) -> QWidget:
        self._roles = QTabWidget()
        self._drawing_tab = self._build_caster_tab()
        self._producing_tab = self._build_producer_tab()
        self._roles.addTab(self._drawing_tab, "I'm drawing")
        self._roles.addTab(self._producing_tab, "I'm producing")
        self._messages_tab = self._build_messages_tab()
        self._roles.addTab(self._messages_tab, "Messages")
        self._roles.currentChanged.connect(self._on_role_tab_changed)
        return self._roles

    def _build_caster_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        layout.addWidget(
            _step(
                "1. Paste the room code your producer sent you and press Join room.\n"
                "2. Press Start drawing, then click the window you want to draw on.\n"
                "When your producer spectates a match, it shows in your Match tab too."
            )
        )

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("Your name"))
        self._caster_edit = QLineEdit(self._settings.telestrator.caster_id)
        self._caster_edit.setPlaceholderText("blank → caster1, caster2, …")
        self._caster_edit.setToolTip(
            "The name the producer sees in the commentator list. Saved on this "
            "machine; left blank, the relay numbers you."
        )
        self._caster_edit.editingFinished.connect(self._on_caster_changed)
        name_row.addWidget(self._caster_edit, 1)
        layout.addLayout(name_row)
        layout.addWidget(_muted("Leave it blank and you will be caster1, caster2, …"))

        actions = QHBoxLayout()
        self._draw_button = QPushButton("Start drawing")
        self._draw_button.setMinimumHeight(38)
        self._draw_button.setStyleSheet("font-size: 15px; font-weight: 600;")
        self._draw_button.clicked.connect(self._launch_overlay)
        actions.addWidget(self._draw_button)

        self._stop_draw_button = QPushButton("Stop drawing")
        self._stop_draw_button.setEnabled(False)
        self._stop_draw_button.clicked.connect(self._stop_drawing)
        actions.addWidget(self._stop_draw_button)
        actions.addStretch(1)
        layout.addLayout(actions)

        self._draw_hint = _muted(
            "A small toolbar appears over that window: draw, erase, undo, and Interact "
            "to click through to the app underneath."
        )
        layout.addWidget(self._draw_hint)

        layout.addStretch(1)
        return page

    def _build_producer_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        layout.addWidget(
            _step(
                "1. Press Generate a code, then Join room.\n"
                "2. Press Copy code and send it to your casters. Only give it to them: "
                "whoever has it can draw on the stream.\n"
                "3. Add the link below to OBS as a Browser Source."
            )
        )
        code_row = QHBoxLayout()
        self._new_code_button = QPushButton("Generate a code")
        self._new_code_button.clicked.connect(self._new_room_code)
        code_row.addWidget(self._new_code_button)
        copy_code = QPushButton("Copy code")
        copy_code.clicked.connect(lambda: self._copy(self._room_edit.text(), "Room code"))
        code_row.addWidget(copy_code)
        code_row.addStretch(1)
        layout.addLayout(code_row)
        layout.addWidget(self._link_row("OBS overlay", "overlay", OVERLAY_URL_HINT))

        share_row = QHBoxLayout()
        self._share_check = QCheckBox("Share the match with this room")
        self._share_check.setChecked(self._settings.telestrator.share_match)
        self._share_check.setToolTip(
            "Casters in this room see your match in their Match tab without spectating it. "
            "They can also set their game to your clock."
        )
        self._share_check.toggled.connect(self._on_share_toggled)
        share_row.addWidget(self._share_check)
        self._share_status = _muted("")
        share_row.addWidget(self._share_status, 1)
        layout.addLayout(share_row)

        header = QHBoxLayout()
        self._casters_summary = QLabel("Nobody is connected.")
        self._casters_summary.setStyleSheet("color: #9aa4b2;")
        header.addWidget(self._casters_summary, 1)

        clear_all = QPushButton("Clear all")
        clear_all.setToolTip("Wipe every commentator's drawing")
        clear_all.clicked.connect(lambda: self._send("clear_all"))
        header.addWidget(clear_all)
        layout.addLayout(header)

        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QScrollArea.Shape.NoFrame)
        self._caster_rows_host = QWidget()
        self._caster_rows = QVBoxLayout(self._caster_rows_host)
        self._caster_rows.setContentsMargins(0, 0, 0, 0)
        self._caster_rows.setSpacing(6)
        self._caster_rows.addStretch(1)
        area.setWidget(self._caster_rows_host)
        layout.addWidget(area, 1)

        self._build_producer_advanced(layout)
        return page

    def _build_messages_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(QLabel("When a message arrives"))
        self._display_combo = QComboBox()
        for value, label in DISPLAY_MODES:
            self._display_combo.addItem(label, value)
        index = self._display_combo.findData(
            self._settings.telestrator.message_display
        )
        self._display_combo.setCurrentIndex(index if index >= 0 else 0)
        self._display_combo.setToolTip(
            "Each person chooses this on their own machine. Flip it here to "
            "compare the producer experience without opening Settings."
        )
        self._display_combo.currentIndexChanged.connect(self._on_display_mode_changed)
        top.addWidget(self._display_combo, 1)

        preview = QPushButton("Preview")
        preview.setToolTip("Show a sample message using the selected style")
        preview.clicked.connect(self._preview_message)
        top.addWidget(preview)

        self._popout_button = QPushButton("Pop out")
        self._popout_button.setToolTip("Open the conversation in its own always-on-top window")
        self._popout_button.clicked.connect(
            lambda: self._open_comms_window(activate=True)
        )
        top.addWidget(self._popout_button)
        layout.addLayout(top)

        self._display_help = _muted(
            DISPLAY_MODE_HELP.get(
                self._settings.telestrator.message_display, DISPLAY_MODE_HELP["corner"]
            )
        )
        layout.addWidget(self._display_help)

        self._comms_panel = CommsPanel()
        self._comms_panel.send_requested.connect(self._send_message)
        layout.addWidget(self._comms_panel, 1)
        return page

    def _build_producer_advanced(self, layout: QVBoxLayout) -> None:
        body, content = self._collapsible(layout, "Advanced")

        content.addWidget(
            _muted(
                "Co-producer controls in a browser: open the link below on any device "
                "to hide or clear commentators' drawings. That page can't draw and "
                "can't capture for OBS — it is only a remote for the buttons here."
            )
        )
        content.addWidget(
            self._link_row("Co-producer controls", "control", CONTROL_URL_HINT)
        )

        body.setVisible(False)

    def _link_row(self, label: str, kind: str, hint: str) -> QWidget:
        holder = QWidget()
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)

        row = QHBoxLayout()
        row.addWidget(QLabel(label))

        field = QLineEdit()
        field.setReadOnly(True)
        field.setPlaceholderText("Join a room to get the link")
        row.addWidget(field, 1)

        copy = QPushButton("Copy")
        copy.clicked.connect(lambda: self._copy(field.text(), label))
        row.addWidget(copy)

        open_button = QPushButton("Open")
        open_button.clicked.connect(lambda: self._open(field.text()))
        row.addWidget(open_button)
        layout.addLayout(row)
        layout.addWidget(_muted(hint))

        if kind == "overlay":
            self._overlay_url = field
        else:
            self._control_url = field
        return holder

    def _collapsible(self, layout: QVBoxLayout, caption: str) -> tuple[QWidget, QVBoxLayout]:
        toggle = QPushButton()
        toggle.setText(f"{caption} ▸")
        toggle.setCheckable(True)
        toggle.setFlat(True)
        toggle.setStyleSheet(
            "QPushButton { border: none; color: #9aa4b2; text-align: left; padding: 2px 0; }"
            " QPushButton:hover { color: #e6eaf2; }"
        )
        layout.addWidget(toggle, 0, Qt.AlignmentFlag.AlignLeft)

        body = QWidget()
        content = QVBoxLayout(body)
        content.setContentsMargins(12, 4, 0, 4)
        content.setSpacing(8)
        layout.addWidget(body)

        def on_toggle(checked: bool) -> None:
            body.setVisible(checked)
            toggle.setText(f"{caption} {'▾' if checked else '▸'}")

        toggle.toggled.connect(on_toggle)
        return body, content

    # ── connection lifecycle ───────────────────────────────────────────────
    def _ws_url(self) -> str:
        # The app only ever talks to the hosted relay: producers should not have
        # to run a server, and a loopback room silently excludes everyone else.
        return self._settings.telestrator.relay_url.strip() or HOSTED_RELAY_URL

    def _http_base(self) -> str:
        settings = self._settings.telestrator
        public = settings.public_url.strip().rstrip("/")
        if public:
            return public

        base = settings.relay_url.strip() or HOSTED_RELAY_URL
        return base.split("/ws", 1)[0].replace("wss://", "https://").replace("ws://", "http://")

    def _join(self) -> None:
        code = normalise_room(self._room_edit.text())
        if code is None:
            QMessageBox.information(
                self,
                "Telestrator",
                "There is no room code yet. Casters get it from the producer. Producers "
                "press Generate a code under “I'm producing”.",
            )
            self._room_edit.setFocus()
            return

        settings = self._settings.telestrator
        self._room_edit.setText(code)
        settings.room_code = code
        settings.room_password = self._password_edit.text()
        save_settings(self._settings)
        self._clear_messages()
        self._refresh_links()

        self._connect()
        self._joined = True
        self._refresh_links()
        self._update_buttons()

    def _leave(self) -> None:
        self._stop_sharing()
        self._stop_drawing()
        self._disconnect()
        self._joined = False
        self._layers = {}
        self._clear_messages()
        self._peers = []
        self._self_name = ""
        self._render_casters()
        self._sync_message_state()
        if self._popup is not None:
            self._popup.hide()
        if self._comms_window is not None:
            self._comms_window.hide()
        self._set_status("Not joined.", STATUS_IDLE)
        self._update_buttons()

    # ── sharing the match ──────────────────────────────────────────────────
    def set_match_sharing(
        self,
        room_match: RoomMatch,
        own_match: Callable[[], tuple[float, dict[str, Any]] | None],
        team_names: Callable[[], dict[str, str]],
    ) -> None:
        self._room_match = room_match
        self._own_match = own_match
        self._team_names = team_names

    def _on_share_toggled(self, on: bool) -> None:
        self._settings.telestrator.share_match = on
        save_settings(self._settings)
        self._share_match()

    @property
    def _is_lead(self) -> bool:
        """The room's producer, not just someone who spectates the same match."""
        settings = self._settings.telestrator
        return self._settings.ui.role == "producer" or (
            bool(settings.own_room_code) and settings.own_room_code == settings.room_code
        )

    def _share_match(self) -> None:
        self._share_status.setText(self._share_now())

    def _share_now(self) -> str:
        """Share what is new; returns what to tell the producer."""
        link = self._link
        if self._settings.ui.role == "caster" or not self._share_check.isChecked():
            self._stop_sharing()
            return ""
        if link is None or not link.connected:
            self._last_shared = None  # the room forgot it too
            return "Starts when you join the room."
        if not link.shares_match:
            return "This room server cannot do that yet."
        other = self._room_match.newest
        if other is not None and self._room_match.fresh and (other.lead or not self._is_lead):
            self._last_shared = None
            return f"{other.sender} shares the match with this room."
        own = self._own_match()
        if own is None:
            self._stop_sharing()
            return "Starts when you spectate a match."
        age, match = own
        me = match.get("activePlayer")
        if isinstance(me, dict) and me and "error" not in me:
            self._stop_sharing()
            return "Not while you play in the match yourself."
        if match is not self._last_shared:
            parts = {key: match.get(key) for key in ("gameData", "allPlayers", "events")}
            if link.send_match(
                {"lead": self._is_lead, "age": age, "teams": self._team_names(), "data": parts}
            ):
                self._last_shared = match
        return "Casters in this room see your match."

    def _stop_sharing(self) -> None:
        if self._last_shared is not None:
            self._last_shared = None
            if self._link is not None:
                self._link.send_match({"data": None})

    def _clear_messages(self) -> None:
        self._messages.clear()
        self._message_ids.clear()
        self._unread = 0
        self._comms_panel.clear()
        if self._comms_window is not None:
            self._comms_window.panel.clear()
        self._update_unread()

    def _connect(self) -> None:
        code = normalise_room(self._settings.telestrator.room_code)
        if code is None:
            return

        self._disconnect()
        display_name = (
            self._caster_edit.text().strip()
            or self._settings.telestrator.producer_name.strip()
        )
        self._link = ControlLink(
            self._ws_url(),
            room=code,
            password=self._settings.telestrator.room_password,
            display_name=display_name,
            on_snapshot=lambda snapshot: self._events.append(("snapshot", snapshot)),
            on_status=lambda connected: self._events.append(("status", connected)),
            on_event=lambda event: self._events.append(
                (str(event.get("type") or "event"), event)
            ),
            on_match=self._room_match.put,
        )
        self._link.start()
        self._comms_panel.set_connected(False)
        if self._comms_window is not None:
            self._comms_window.panel.set_connected(False)
        self._set_status("Connecting…", STATUS_WARN)
        self._refresh_links()

    def _disconnect(self) -> None:
        if self._link is not None:
            self._link.stop()
            self._link = None
        self._last_shared = None
        self._room_match.clear()

    # ── UI updates ─────────────────────────────────────────────────────────
    def _drain_events(self) -> None:
        while self._events:
            kind, payload = self._events.popleft()
            if kind == "snapshot":
                self._apply_snapshot(payload)
            elif kind == "status":
                self._apply_status(bool(payload))
            elif kind == "chat":
                self._incoming_message(payload)
            elif kind == "chat_history":
                self._apply_history(payload)
            elif kind == "presence":
                self._apply_presence(payload)
            elif kind == "error":
                detail = payload.get("detail") if isinstance(payload, dict) else ""
                if detail:
                    self._set_status(str(detail), STATUS_WARN)

    def _apply_status(self, connected: bool) -> None:
        if connected:
            self._joined = True
            if self._link is not None and self._link.assigned_name:
                self._self_name = self._link.assigned_name
            self._sync_message_state()
            self._update_buttons()
            self._set_status(f"Connected to {self._settings.telestrator.room_code}.", STATUS_OK)
        elif self._joined:
            self._sync_message_state()
            if self._link is not None and self._link.gave_up:
                detail = self._link.last_error
                self._leave()
                self._set_status(detail, STATUS_WARN)
            else:
                self._set_status("Reconnecting…", STATUS_WARN)

    def _apply_snapshot(self, snapshot: dict) -> None:
        layers = snapshot.get("layers") if isinstance(snapshot, dict) else None
        if not isinstance(layers, dict):
            return
        self._layers = layers
        self._render_casters()

    # ── room messages ──────────────────────────────────────────────────────
    def _apply_history(self, event: dict) -> None:
        messages = event.get("messages")
        if not isinstance(messages, list):
            return
        for message in messages:
            if self._record_message(message) and self._comms_window is not None:
                self._comms_window.panel.add_message(message)

    def _apply_presence(self, event: dict) -> None:
        peers = event.get("peers")
        if not isinstance(peers, list):
            return
        self._peers = [
            peer
            for peer in peers
            if isinstance(peer, dict) and isinstance(peer.get("name"), str)
        ]
        self._sync_message_state()

    def _incoming_message(self, message: dict) -> None:
        if not self._record_message(message):
            return
        if self._comms_window is not None:
            self._comms_window.panel.add_message(message)

        me = self._self_name
        if not me and self._link is not None:
            me = self._link.assigned_name
        if me and message.get("sender") == me:
            return

        self._unread += 1
        self._update_unread()
        self._display_message(message)

    def _record_message(self, message: dict) -> bool:
        if not isinstance(message, dict):
            return False
        text = message.get("text")
        sender = message.get("sender")
        if not isinstance(text, str) or not isinstance(sender, str):
            return False

        message_id = message.get("id")
        if message_id is not None:
            if message_id in self._message_ids:
                return False
            self._message_ids.add(message_id)
        self._messages.append(message)
        del self._messages[:-250]
        self._comms_panel.add_message(message)
        return True

    def _display_message(self, message: dict, *, force: bool = False) -> None:
        # While the drawing overlay is up it owns the on-screen notification:
        # showing the same message from the page too would double it.
        if self._overlay is not None and not force:
            return

        mode = self._settings.telestrator.message_display
        if mode in ("corner", "both"):
            self._show_popup(message)
        if mode in ("window", "both"):
            self._open_comms_window(activate=False)

    def _show_popup(self, message: dict) -> None:
        if self._popup is None:
            self._popup = MessagePopup(self)
            self._popup.activated.connect(self._open_comms_window)

        settings = self._settings.telestrator
        self._popup.push(
            message,
            target=self._popup_target(),
            corner=settings.message_popup_corner,
            seconds=settings.message_popup_seconds,
            capture_hidden=settings.message_hide_from_capture,
        )

    def _popup_target(self) -> QRect:
        window = self.window()
        if window is not None and window.isVisible() and not window.isMinimized():
            return window.frameGeometry()
        screen = QGuiApplication.primaryScreen()
        return screen.availableGeometry() if screen is not None else QRect(0, 0, 1280, 720)

    def _open_comms_window(self, activate: bool = True) -> None:
        if self._comms_window is None:
            self._comms_window = CommsWindow(self)
            self._comms_window.panel.send_requested.connect(self._send_message)
            self._comms_window.panel.add_history(self._messages)
        self._comms_window.set_capture_hidden(
            self._settings.telestrator.message_hide_from_capture
        )
        self._sync_message_state()
        self._comms_window.open(activate=activate)

    def _send_message(self, text: str, recipient: str) -> None:
        if self._link is not None and self._link.send_chat(text, recipient):
            self._set_status("Message sent.", STATUS_OK)
            return
        self._set_status("Not connected — join the room before sending.", STATUS_WARN)

    def _on_display_mode_changed(self) -> None:
        value = str(self._display_combo.currentData() or "corner")
        self._settings.telestrator.message_display = value  # type: ignore[assignment]
        save_settings(self._settings)
        self._display_help.setText(DISPLAY_MODE_HELP.get(value, ""))
        if self._overlay is not None:
            self._overlay.apply_message_settings(self._settings)

    def _preview_message(self) -> None:
        sample = {
            "id": f"preview-{id(self)}",
            "sender": self._self_name or "Producer",
            "role": "producer",
            "text": (
                "This is how a room message will look. You can reply from the "
                "Messages tab, the pop-out window, or the overlay."
            ),
            "to": "",
            "at": time.time(),
        }
        if self._settings.telestrator.message_display == "panel":
            self._roles.setCurrentWidget(self._messages_tab)
            self._set_status("Messages appear in this tab and the overlay panel.", STATUS_OK)
        else:
            self._display_message(sample, force=True)

    def _sync_message_state(self) -> None:
        connected = bool(self._link is not None and self._link.connected)
        name = self._self_name
        if not name and self._link is not None:
            name = self._link.assigned_name
        self._comms_panel.set_connected(connected, name)
        self._comms_panel.set_peers(self._peers)
        if self._comms_window is not None:
            self._comms_window.panel.set_connected(connected, name)
            self._comms_window.panel.set_peers(self._peers)

    def _on_role_tab_changed(self, index: int) -> None:
        if index == self._roles.indexOf(self._messages_tab):
            self._unread = 0
            self._update_unread()

    def _update_unread(self) -> None:
        index = self._roles.indexOf(self._messages_tab)
        if index < 0:
            return
        label = "Messages" if not self._unread else f"Messages ({self._unread})"
        self._roles.setTabText(index, label)

    def _set_status(self, text: str, style: str) -> None:
        self._status_label.setText(text)
        self._status_label.setStyleSheet(style)

    def _render_casters(self) -> None:
        while self._caster_rows.count() > 1:
            item = self._caster_rows.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        connected = sum(1 for layer in self._layers.values() if layer.get("connected"))
        if not self._layers:
            self._casters_summary.setText("Nobody is connected.")
            return

        self._casters_summary.setText(
            f"{len(self._layers)} commentator(s), {connected} connected "
            f"(room holds up to {MAX_LAYERS})"
        )

        for name in sorted(self._layers):
            row = self._caster_row(name, self._layers[name])
            self._caster_rows.insertWidget(self._caster_rows.count() - 1, row)

    def _caster_row(self, name: str, layer: dict) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(8, 4, 8, 4)

        label = QLabel(name)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setStyleSheet("font-weight: 700;")
        layout.addWidget(label)

        state = "connected" if layer.get("connected") else "offline"
        strokes = len(layer.get("strokes") or [])
        detail = QLabel(f"{strokes} strokes · {state}")
        detail.setStyleSheet("color: #9aa4b2;")
        layout.addWidget(detail, 1)

        visible = bool(layer.get("visible", True))
        toggle = QPushButton("Hide" if visible else "Show")
        toggle.clicked.connect(lambda: self._send("set_visible", caster=name, visible=not visible))
        layout.addWidget(toggle)

        clear = QPushButton("Clear")
        clear.clicked.connect(lambda: self._send("clear_one", caster=name))
        layout.addWidget(clear)

        remove = QPushButton("Remove")
        remove.setToolTip("Take this commentator off the list straight away")
        remove.clicked.connect(lambda: self._send("remove", caster=name))
        layout.addWidget(remove)
        return row

    def _refresh_links(self) -> None:
        key = normalise_room(self._settings.telestrator.room_code)
        if key is None:
            self._overlay_url.clear()
            self._control_url.clear()
            return

        base = self._http_base()
        password = self._settings.telestrator.room_password
        query = f"room={quote(key)}"
        if password:
            query += f"&password={quote(password)}"

        self._overlay_url.setText(f"{base}/overlay?{query}")
        self._control_url.setText(f"{base}/control?{query}")

    def _update_buttons(self) -> None:
        self._join_button.setEnabled(not self._joined)
        # The link for OBS and new drawings would go to another room than this page.
        for field in (self._room_edit, self._password_edit, self._new_code_button):
            field.setEnabled(not self._joined)
            field.setToolTip("Leave the room to change this." if self._joined else "")
        self._leave_button.setEnabled(self._joined)
        self._draw_button.setEnabled(True)

    # ── drawing surface ────────────────────────────────────────────────────
    def _launch_overlay(self) -> None:
        if normalise_room(self._settings.telestrator.room_code) is None:
            QMessageBox.information(
                self, "Telestrator", "Join a room first. Your producer has the code."
            )
            return
        if self._overlay is not None:
            self._set_status("Already drawing.", STATUS_OK)
            return

        try:
            from league_cast_assist.ui.telestrator_overlay import list_windows
        except Exception as error:  # noqa: BLE001 - overlay module unavailable
            QMessageBox.warning(self, "Telestrator", f"Drawing overlay unavailable: {error}")
            return

        windows = [
            (hwnd, title)
            for hwnd, title in list_windows()
            if title not in ("", "LeagueCastAssist")
        ]
        if not windows:
            QMessageBox.information(
                self,
                "Telestrator",
                "No windows to draw on yet. Open the League client or your Discord "
                "stream, then press Start drawing again.",
            )
            return

        dialog = _WindowPickerDialog(windows, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        title = dialog.title
        handle = dialog.handle

        if "LeagueCastAssist" in title and "Now Playing" not in title:
            QMessageBox.information(
                self,
                "Telestrator",
                "That is LeagueCastAssist itself. Pick the League client or your "
                "stream window instead.",
            )
            return

        self._start_overlay(title, handle)

    def _start_overlay(self, title: str, handle: int | None = None) -> None:
        try:
            from league_cast_assist.telestrator import StrokePublisher
            from league_cast_assist.ui.telestrator_overlay import TelestratorOverlay
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, "Telestrator", f"Drawing overlay unavailable: {error}")
            return

        settings = self._settings.telestrator
        # The game window has no title bar to protect, so the surface covers all
        # of it; a Discord popout keeps its drag bar reachable instead.
        inset = settings.top_inset or (40 if "discord" in title.casefold() else 0)

        self._publisher = StrokePublisher(
            self._caster_edit.text().strip(),
            self._ws_url(),
            room=settings.room_code,
            password=settings.room_password,
        )
        self._publisher.start()

        self._overlay = TelestratorOverlay(
            self._publisher,
            target_title=title,
            top_inset=inset,
            stream_aspect=settings.stream_aspect,
            target_handle=handle,
            settings=self._settings,
        )
        try:
            self._overlay.start()
            self._overlay.closed.connect(self._on_overlay_closed)
        except RuntimeError as error:
            self._publisher.stop()
            self._publisher = None
            self._overlay = None
            QMessageBox.warning(self, "Telestrator", str(error))
            return

        settings.attach_title = title
        save_settings(self._settings)
        self._stop_draw_button.setEnabled(True)
        self._set_status(f"Drawing on “{title}”.", STATUS_OK)

    def _on_overlay_closed(self) -> None:
        """The window under the drawing is gone, as after every game."""
        if self._overlay is None:  # closed by Stop drawing
            return
        self._stop_drawing()
        self._set_status(
            "The window you drew on was closed. Press Start drawing to pick one again.",
            STATUS_WARN,
        )

    def _stop_drawing(self) -> None:
        # Stopping deliberately means the layer should go now, not after the
        # 90-second reconnect window -- otherwise producers end up staring at
        # their own leftover caster rows.
        own_name = self._publisher.assigned_name if self._publisher is not None else ""
        if self._publisher is not None:
            self._publisher.stop()
            self._publisher = None
        if self._overlay is not None:
            overlay, self._overlay = self._overlay, None
            overlay.close()
        if own_name:
            self._send("remove", caster=own_name)
        self._stop_draw_button.setEnabled(False)

    # ── settings handlers ──────────────────────────────────────────────────
    def _copy(self, text: str, label: str) -> None:
        if not text:
            return
        QGuiApplication.clipboard().setText(text)
        self._set_status(f"{label} copied.", STATUS_OK)

    def _open(self, url: str) -> None:
        if url:
            QDesktopServices.openUrl(QUrl(url))

    def _send(self, action: str, **properties) -> None:
        if self._link is not None:
            self._link.send(action, **properties)

    def _new_room_code(self) -> None:
        # The code is what lets somebody draw on the broadcast, so it cannot be a guess.
        code = "-".join(
            [
                secrets.choice(ROOM_WORDS),
                *("".join(secrets.choice(CODE_LETTERS) for _ in range(4)) for _ in range(2)),
            ]
        )
        self._room_edit.setText(code)
        self._settings.telestrator.own_room_code = code
        self._on_room_changed()

    def _on_room_changed(self) -> None:
        code = normalise_room(self._room_edit.text())
        if code is None:
            self._settings.telestrator.room_code = ""
            self._refresh_links()
            return

        self._room_edit.setText(code)
        self._settings.telestrator.room_code = code
        save_settings(self._settings)
        self._refresh_links()

    def _on_password_changed(self) -> None:
        self._settings.telestrator.room_password = self._password_edit.text()
        save_settings(self._settings)
        self._refresh_links()
        if self._joined:
            self._connect()

    def _on_caster_changed(self) -> None:
        self._settings.telestrator.caster_id = self._caster_edit.text().strip()
        save_settings(self._settings)
        if self._joined:
            # The room link's display name is also the chat identity.
            self._connect()

    def shutdown(self) -> None:
        """Stop every background worker (called when the app closes)."""
        self._share_timer.stop()
        self._stop_sharing()
        self._poll.stop()
        self._stop_drawing()
        self._disconnect()
        if self._popup is not None:
            self._popup.close()
            self._popup = None
        if self._comms_window is not None:
            self._comms_window.force_close()
            self._comms_window = None

    def set_role(self, role: str | None) -> None:
        """Casters see only drawing, producers only producing; both see both."""
        # Qt moves off a hidden current tab on its own (often to Messages), so
        # decide from what was showing before anything is hidden.
        was_hidden_role_tab = self._roles.currentWidget() is (
            self._drawing_tab if role == "producer" else self._producing_tab
        ) and role in ("caster", "producer")
        self._roles.setTabVisible(self._roles.indexOf(self._drawing_tab), role != "producer")
        self._roles.setTabVisible(self._roles.indexOf(self._producing_tab), role != "caster")
        if was_hidden_role_tab or not self._roles.isTabVisible(self._roles.currentIndex()):
            target = self._producing_tab if role == "producer" else self._drawing_tab
            self._roles.setCurrentWidget(target)

    def apply_settings(self, settings: AppSettings) -> None:
        """Adopt a settings object replaced by the Settings dialog.

        The main window deep-copies settings while the dialog is open, so the
        page has to be handed the new object or it would keep using stale
        notification choices.
        """
        previous_name = (
            self._caster_edit.text().strip()
            or self._settings.telestrator.producer_name.strip()
        )
        self._settings = settings
        index = self._display_combo.findData(settings.telestrator.message_display)
        self._display_combo.blockSignals(True)
        self._display_combo.setCurrentIndex(index if index >= 0 else 0)
        self._display_combo.blockSignals(False)
        self._display_help.setText(
            DISPLAY_MODE_HELP.get(settings.telestrator.message_display, "")
        )
        if self._comms_window is not None:
            self._comms_window.set_capture_hidden(
                settings.telestrator.message_hide_from_capture
            )
        if self._popup is not None:
            self._popup.set_capture_hidden(
                settings.telestrator.message_hide_from_capture
            )
        if self._overlay is not None:
            self._overlay.apply_message_settings(settings)

        current_name = (
            self._caster_edit.text().strip()
            or settings.telestrator.producer_name.strip()
        )
        if self._joined and current_name != previous_name:
            self._connect()
