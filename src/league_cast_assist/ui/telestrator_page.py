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
from collections import deque
from urllib.parse import quote

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.config import AppSettings, save_settings
from league_cast_assist.telestrator import ControlLink, RelayServer
from league_cast_assist.telestrator.protocol import (
    MAX_LAYERS,
    MAX_PASSWORD_LENGTH,
    MAX_ROOM_CODE,
    normalise_room,
)

LOGGER = logging.getLogger(__name__)

CONTROL_URL_HINT = (
    "Hide or clear a commentator from any browser. It cannot draw; it does not "
    "feed OBS. Only useful when a second person is helping produce."
)
OVERLAY_URL_HINT = "Paste into an OBS Browser Source: 1920x1080, transparent, no CSS."
HOSTED_RELAY_URL = "wss://lca.budaslounge.com/telestrator/ws"
HOSTED_PUBLIC_URL = "https://lca.budaslounge.com/telestrator"

# Short, unambiguous words plus three digits: a code like "ember-412" can be said
# out loud without spelling anything, unlike a random string.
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
            QLabel(
                "Pick the window your viewers are watching — the League client, or "
                "your Discord stream popout."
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


class TelestratorPage(QWidget):
    page_title = "Telestrator"

    def __init__(self, settings: AppSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Telestrator")

        self._settings = settings
        self._relay: RelayServer | None = None
        self._link: ControlLink | None = None
        self._overlay = None
        self._publisher = None
        self._layers: dict[str, dict] = {}
        self._joined = False

        # Worker-thread callbacks land in this queue; a UI-thread timer drains
        # it. Nothing touches a Qt object off-thread.
        self._events: deque[tuple[str, object]] = deque(maxlen=200)
        self._poll = QTimer(self)
        self._poll.setInterval(50)
        self._poll.timeout.connect(self._drain_events)
        self._poll.start()

        self._build()
        self._refresh_links()

        if normalise_room(self._settings.telestrator.room_code):
            self._set_status("Not joined — press Join room.", STATUS_IDLE)
        else:
            self._set_status("Enter the room code your host gave you.", STATUS_IDLE)

    # ── construction ───────────────────────────────────────────────────────
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        header = QHBoxLayout()
        title = QLabel("Shared drawing")
        title.setStyleSheet("font-size: 20px; font-weight: 600;")
        header.addWidget(title)
        header.addStretch(1)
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
        self._roles.addTab(self._build_caster_tab(), "I'm drawing")
        self._roles.addTab(self._build_producer_tab(), "I'm producing")
        return self._roles

    def _build_caster_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        layout.addWidget(
            _step(
                "1. Type the room code your host gave you and press Join room.\n"
                "2. Press Start drawing, then click the window you want to draw on."
            )
        )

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

        self._build_caster_advanced(layout)
        layout.addStretch(1)
        return page

    def _build_caster_advanced(self, layout: QVBoxLayout) -> None:
        body, content = self._collapsible(layout, "Advanced")
        self._caster_edit = QLineEdit(self._settings.telestrator.caster_id)
        self._caster_edit.setPlaceholderText("blank → caster1, caster2, …")
        self._caster_edit.setToolTip(
            "The name the producer sees. Saved on this machine; blank lets the relay number you."
        )
        self._caster_edit.editingFinished.connect(self._on_caster_changed)

        row = QHBoxLayout()
        row.addWidget(QLabel("Display name"))
        row.addWidget(self._caster_edit, 1)
        content.addLayout(row)
        body.setVisible(False)

    def _build_producer_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        layout.addWidget(_step("Share the room code (and password) with your commentators."))
        layout.addWidget(self._link_row("OBS overlay", "overlay", OVERLAY_URL_HINT))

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

    def _build_producer_advanced(self, layout: QVBoxLayout) -> None:
        body, content = self._collapsible(layout, "Advanced")

        new_code_row = QHBoxLayout()
        self._new_code_button = QPushButton("Generate a code")
        self._new_code_button.setToolTip("A code that is easy to say out loud, like ember-412")
        self._new_code_button.clicked.connect(self._new_room_code)
        new_code_row.addWidget(self._new_code_button)

        self._copy_code_button = QPushButton("Copy code")
        self._copy_code_button.clicked.connect(
            lambda: self._copy(self._room_edit.text(), "Room code")
        )
        new_code_row.addWidget(self._copy_code_button)
        new_code_row.addStretch(1)
        content.addLayout(new_code_row)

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

        host_row = QHBoxLayout()
        self._host_check = QCheckBox("Host the room on this machine")
        self._host_check.setToolTip(
            "Only for a same-machine/LAN cast. Leave off so commentators anywhere can join."
        )
        self._host_check.setChecked(not self._settings.telestrator.relay_url.strip())
        self._host_check.toggled.connect(self._on_host_toggled)
        host_row.addWidget(self._host_check)

        host_row.addWidget(QLabel("Port"))
        self._port_spin = QSpinBox()
        self._port_spin.setRange(1024, 65535)
        self._port_spin.setValue(self._settings.telestrator.port)
        self._port_spin.setFixedWidth(90)
        self._port_spin.valueChanged.connect(self._on_port_changed)
        host_row.addWidget(self._port_spin)
        host_row.addStretch(1)
        content.addLayout(host_row)

        self._host_label = _muted("")
        content.addWidget(self._host_label)
        body.setVisible(False)
        self._refresh_host_label()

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
        target = self._settings.telestrator.relay_url.strip()
        if target:
            return target
        return f"ws://127.0.0.1:{self._settings.telestrator.port}/ws"

    def _http_base(self) -> str:
        settings = self._settings.telestrator
        if not settings.relay_url.strip():
            return f"http://127.0.0.1:{settings.port}"

        public = settings.public_url.strip().rstrip("/")
        if public:
            return public

        base = settings.relay_url.strip()
        return base.split("/ws", 1)[0].replace("wss://", "https://").replace("ws://", "http://")

    def _join(self) -> None:
        code = normalise_room(self._room_edit.text())
        if code is None:
            QMessageBox.information(
                self,
                "Telestrator",
                "Type the room code first. It is 3–32 characters: letters, digits, - or _. "
                "Your host has it.",
            )
            self._room_edit.setFocus()
            return

        settings = self._settings.telestrator
        self._room_edit.setText(code)
        settings.room_code = code
        settings.room_password = self._password_edit.text()
        save_settings(self._settings)
        self._refresh_links()

        if not settings.relay_url.strip() and self._relay is None:
            try:
                self._relay = RelayServer(port=settings.port)
                self._relay.start()
            except RuntimeError as error:
                self._relay = None
                QMessageBox.warning(self, "Telestrator", str(error))
                return

        self._connect()
        self._joined = True
        self._refresh_links()
        self._update_buttons()

    def _leave(self) -> None:
        self._stop_drawing()
        self._disconnect()
        if self._relay is not None:
            self._relay.stop()
            self._relay = None
        self._joined = False
        self._layers = {}
        self._render_casters()
        self._set_status("Not joined.", STATUS_IDLE)
        self._update_buttons()

    def _connect(self) -> None:
        code = normalise_room(self._settings.telestrator.room_code)
        if code is None:
            return

        self._disconnect()
        self._link = ControlLink(
            self._ws_url(),
            room=code,
            password=self._settings.telestrator.room_password,
            on_snapshot=lambda snapshot: self._events.append(("snapshot", snapshot)),
            on_status=lambda connected: self._events.append(("status", connected)),
        )
        self._link.start()
        self._set_status("Connecting…", STATUS_WARN)
        self._refresh_links()

    def _disconnect(self) -> None:
        if self._link is not None:
            self._link.stop()
            self._link = None

    # ── UI updates ─────────────────────────────────────────────────────────
    def _drain_events(self) -> None:
        while self._events:
            kind, payload = self._events.popleft()
            if kind == "snapshot":
                self._apply_snapshot(payload)
            else:
                self._apply_status(bool(payload))

    def _apply_status(self, connected: bool) -> None:
        if connected:
            self._joined = True
            self._update_buttons()
            self._set_status(f"Connected to {self._settings.telestrator.room_code}.", STATUS_OK)
        elif self._joined:
            self._set_status("Reconnecting…", STATUS_WARN)

    def _apply_snapshot(self, snapshot: dict) -> None:
        layers = snapshot.get("layers") if isinstance(snapshot, dict) else None
        if not isinstance(layers, dict):
            return
        self._layers = layers
        self._render_casters()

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

        layout.addWidget(QLabel(f"<b>{name}</b>"))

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

    def _refresh_host_label(self) -> None:
        settings = self._settings.telestrator
        if settings.relay_url.strip():
            self._host_label.setText(
                "Using the hosted relay. Commentators anywhere can join with the code."
            )
        else:
            self._host_label.setText(
                f"Relay runs here on ws://127.0.0.1:{settings.port}/ws — only this machine "
                "or your LAN can reach it."
            )

        hosting = not settings.relay_url.strip()
        self._port_spin.setEnabled(hosting)
        self._host_check.blockSignals(True)
        self._host_check.setChecked(hosting)
        self._host_check.blockSignals(False)

    def _update_buttons(self) -> None:
        self._join_button.setEnabled(not self._joined)
        self._leave_button.setEnabled(self._joined or self._relay is not None)
        self._draw_button.setEnabled(True)

    # ── drawing surface ────────────────────────────────────────────────────
    def _launch_overlay(self) -> None:
        if normalise_room(self._settings.telestrator.room_code) is None:
            QMessageBox.information(
                self, "Telestrator", "Join a room first — ask your host for the code."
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
        )
        try:
            self._overlay.start()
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

    def _stop_drawing(self) -> None:
        if self._publisher is not None:
            self._publisher.stop()
            self._publisher = None
        if self._overlay is not None:
            self._overlay.close()
            self._overlay = None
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
        code = f"{secrets.choice(ROOM_WORDS)}-{secrets.randbelow(1000):03d}"
        self._room_edit.setText(code)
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

    def _on_port_changed(self, value: int) -> None:
        self._settings.telestrator.port = value
        save_settings(self._settings)
        self._refresh_links()
        self._refresh_host_label()

    def _on_host_toggled(self, checked: bool) -> None:
        settings = self._settings.telestrator
        settings.relay_url = "" if checked else HOSTED_RELAY_URL
        settings.public_url = f"http://127.0.0.1:{settings.port}" if checked else HOSTED_PUBLIC_URL
        save_settings(self._settings)

        if self._joined:
            self._leave()
            self._join()
        else:
            self._refresh_host_label()
            self._refresh_links()

    def shutdown(self) -> None:
        """Stop every background worker (called when the app closes)."""
        self._poll.stop()
        self._stop_drawing()
        self._disconnect()
        if self._relay is not None:
            self._relay.stop()
            self._relay = None
