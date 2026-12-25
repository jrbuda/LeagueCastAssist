"""League-style drawing overlay for a Discord stream popout (Windows only).

This is the PySide6 port of the standalone Tkinter telestrator. It draws a
transparent, always-on-top canvas over another application's window, found by
a case-insensitive substring of its title, and publishes the drawing to the
telestrator relay through ``StrokePublisher``.

Usage::

    python -m league_cast_assist.ui.telestrator_overlay --list
    python -m league_cast_assist.ui.telestrator_overlay --title "Stream"
    python -m league_cast_assist.ui.telestrator_overlay --title "Stream" \
        --caster caster1 --server ws://127.0.0.1:8765/ws --room KEY

Close the process (Ctrl+C in the terminal) to stop. When the targeted window
disappears the overlay shuts itself down.
"""

from __future__ import annotations

import argparse
import ctypes
import logging
import sys
import time
from collections.abc import Callable, Sequence
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, TypedDict

from PySide6.QtCore import (
    QAbstractNativeEventFilter,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QGuiApplication,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPalette,
    QPen,
    QPixmap,
    QScreen,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.config import AppSettings
from league_cast_assist.telestrator.client import StrokePublisher
from league_cast_assist.ui.comms import CommsWindow, MessagePopup, popup_rect

if sys.platform != "win32":
    raise SystemExit("The telestrator overlay requires Windows.")

LOGGER = logging.getLogger(__name__)

user32 = ctypes.windll.user32
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
try:
    # Match PySide6's default context instead of the Tk-era per-monitor-v1
    # call, so Qt does not have to replace an awareness we set first.
    user32.SetProcessDpiAwarenessContext.argtypes = [wintypes.HANDLE]
    user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
    dpi_aware = bool(
        user32.SetProcessDpiAwarenessContext(
            ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        )
    )
except (AttributeError, OSError):
    dpi_aware = False
if not dpi_aware:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        try:
            user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass

user32.EnumWindows.argtypes = [
    ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM),
    wintypes.LPARAM,
]
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsZoomed.argtypes = [wintypes.HWND]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
user32.GetForegroundWindow.restype = wintypes.HWND
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
user32.SetWindowLongW.restype = ctypes.c_long
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL


class MONITORINFOEX(ctypes.Structure):
    """Superset of ``MONITORINFO`` that also carries the device name."""

    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.MonitorFromWindow.restype = wintypes.HANDLE
user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFOEX)]
user32.GetMonitorInfoW.restype = wintypes.BOOL

SW_RESTORE = 9
MONITOR_DEFAULTTONEAREST = 2

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x20
WS_EX_LAYERED = 0x80000
WS_EX_NOACTIVATE = 0x08000000

TOOLBAR_HEIGHT = 66
EXPAND_WIDTH = 104
EXPAND_HEIGHT = 27
EXPAND_MARGIN = 8
PANEL_GAP = 5
HIDE_DELAY_SECONDS = 1
FOLLOW_INTERVAL_MS = 100
NETWORK_INTERVAL_MS = 50

# Global hotkey: Ctrl+Alt+D toggles drawing / click-through. It has to be a
# system hotkey because Interact mode deliberately gives the pointer away, and a
# game window can be above our toolbar -- without this there is no way back.
WM_HOTKEY = 0x0312
HOTKEY_ID = 0xB001
HOTKEY_CHAT_ID = 0xB002
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002

# Palette follows the colours in ``league_cast_assist.ui.theme``; the tokens
# live here because that module only exports the combined stylesheet.
UI_BG = "#101319"
UI_PANEL = "#171b24"
UI_BUTTON = "#232a35"
UI_BUTTON_HOVER = "#2d3644"
UI_BUTTON_SELECTED = "#33445b"
UI_BORDER = "#394252"
UI_TEXT = "#e6eaf2"
UI_MUTED = "#9aa4b2"
UI_BLUE = "#5fa8ff"

BRUSH_SIZES = {"S": 3, "M": 7, "L": 14}
COLOURS = {"Red": "#ff3333", "Blue": "#3388ff", "Yellow": "#ffee33"}
COLOUR_ACCENTS = {"Red": "#ff6b6b", "Blue": "#5fa8ff", "Yellow": "#f2d27a"}

# Plain-language labels: the buttons are read by casters, not by us.
TOOLTIPS = {
    "Red": "Draw in red",
    "Blue": "Draw in blue",
    "Yellow": "Draw in yellow",
    "S": "Thin line",
    "M": "Medium line",
    "L": "Thick line",
    "pen": "Draw on the video",
    "eraser": "Drag across a line to erase that whole line",
    "interact": (
        "Click through to the app underneath (what you drew stays visible). "
        "Ctrl+Alt+D brings drawing back"
    ),
    "undo": "Undo the last stroke or erase (Ctrl+Z)",
    "clear": "Erase everything on the board (Ctrl+Z restores it)",
    "calibrate": (
        "If the drawing is offset from the video: drag the blue box to fit it"
    ),
    "auto": "Go back to fitting the video automatically",
    "messages": "Message the room (Ctrl+Alt+M)",
}

WINDOW_FLAGS = (
    Qt.WindowType.FramelessWindowHint
    | Qt.WindowType.WindowStaysOnTopHint
    | Qt.WindowType.Tool
)

# Calibration box: drag a corner or edge to resize, the inside to move.
CALIBRATE_SNAP = 12.0
CALIBRATE_MIN_W = 60.0
CALIBRATE_MIN_H = 40.0
CALIBRATE_HANDLE = 5.0
CALIBRATE_HIT = 10.0

CALIBRATE_CURSORS = {
    "nw": Qt.CursorShape.SizeFDiagCursor,
    "se": Qt.CursorShape.SizeFDiagCursor,
    "ne": Qt.CursorShape.SizeBDiagCursor,
    "sw": Qt.CursorShape.SizeBDiagCursor,
    "n": Qt.CursorShape.SizeVerCursor,
    "s": Qt.CursorShape.SizeVerCursor,
    "e": Qt.CursorShape.SizeHorCursor,
    "w": Qt.CursorShape.SizeHorCursor,
    "move": Qt.CursorShape.SizeAllCursor,
}


def calibration_target(x: float, y: float, rect: QRectF) -> str | None:
    """Which part of the calibration box is under ``(x, y)``.

    Corners win over edges and edges win over the body, so grabbing a corner
    never turns into a move by accident.
    """
    left, top = rect.left(), rect.top()
    right, bottom = rect.right(), rect.bottom()

    if not (left - CALIBRATE_HIT <= x <= right + CALIBRATE_HIT):
        return None
    if not (top - CALIBRATE_HIT <= y <= bottom + CALIBRATE_HIT):
        return None

    near_left = abs(x - left) <= CALIBRATE_HIT
    near_right = abs(x - right) <= CALIBRATE_HIT
    near_top = abs(y - top) <= CALIBRATE_HIT
    near_bottom = abs(y - bottom) <= CALIBRATE_HIT

    if near_left and near_top:
        return "nw"
    if near_right and near_top:
        return "ne"
    if near_left and near_bottom:
        return "sw"
    if near_right and near_bottom:
        return "se"
    if near_top:
        return "n"
    if near_bottom:
        return "s"
    if near_left:
        return "w"
    if near_right:
        return "e"
    return "move"


def dragged_rect(
    rect: QRectF,
    target: str,
    dx: float,
    dy: float,
    canvas_w: float,
    canvas_h: float,
) -> QRectF:
    """Move or resize ``rect`` by a drag of ``(dx, dy)``, kept inside the canvas."""
    left, top = rect.left(), rect.top()
    right, bottom = rect.right(), rect.bottom()

    if target == "move":
        new_left = min(max(left + dx, 0.0), max(canvas_w - rect.width(), 0.0))
        new_top = min(max(top + dy, 0.0), max(canvas_h - rect.height(), 0.0))
        return QRectF(new_left, new_top, rect.width(), rect.height())

    if "w" in target:
        left = min(max(left + dx, 0.0), right - CALIBRATE_MIN_W)
    if "e" in target:
        right = max(min(right + dx, canvas_w), left + CALIBRATE_MIN_W)
    if "n" in target:
        top = min(max(top + dy, 0.0), bottom - CALIBRATE_MIN_H)
    if "s" in target:
        bottom = max(min(bottom + dy, canvas_h), top + CALIBRATE_MIN_H)

    return QRectF(left, top, right - left, bottom - top)


def snapped_rect(
    rect: QRectF, canvas_w: float, canvas_h: float, snap: float = CALIBRATE_SNAP
) -> QRectF:
    """Snap edges that are within ``snap`` pixels of the window border."""
    left, top = rect.left(), rect.top()
    right, bottom = rect.right(), rect.bottom()

    if left <= snap:
        left = 0.0
    if top <= snap:
        top = 0.0
    if canvas_w - right <= snap:
        right = canvas_w
    if canvas_h - bottom <= snap:
        bottom = canvas_h

    return QRectF(left, top, right - left, bottom - top)


class Stroke(TypedDict):
    """A stroke kept as geometry so undo and whole-stroke erase stay exact."""

    points: list[float]
    colour: str
    width: float


class _HotkeyFilter(QAbstractNativeEventFilter):
    """Turns the registered Win32 hotkeys into Python callbacks."""

    def __init__(self, callbacks: dict[int, Callable[[], None]]) -> None:
        super().__init__()
        self._callbacks = callbacks

    def nativeEventFilter(self, event_type: Any, message: Any) -> Any:  # noqa: N802
        try:
            msg = wintypes.MSG.from_address(int(message))
        except Exception:  # noqa: BLE001 - not a Win32 message we understand
            return False, 0

        if msg.message == WM_HOTKEY:
            callback = self._callbacks.get(int(msg.wParam))
            if callback is not None:
                callback()
                return True, 0
        return False, 0


@dataclass(frozen=True)
class _ScreenMapping:
    """Converts physical Win32 pixels of one monitor to Qt logical pixels."""

    factor: float
    logical_origin: tuple[float, float]
    physical_origin: tuple[float, float]

    def point(self, x: float, y: float) -> tuple[float, float]:
        return (
            self.logical_origin[0] + (x - self.physical_origin[0]) / self.factor,
            self.logical_origin[1] + (y - self.physical_origin[1]) / self.factor,
        )

    def length(self, value: float) -> float:
        return value / self.factor


def point_in_rect(
    px: float, py: float, rect: tuple[float, float, float, float]
) -> bool:
    """Return whether a screen-space pointer is inside an (x, y, w, h) rect."""
    x, y, width, height = rect
    return x <= px < x + width and y <= py < y + height


def panel_hover_state(
    is_open: bool,
    last_hover: float,
    pointer: tuple[float, float],
    trigger_rect: tuple[float, float, float, float],
    panel_rect: tuple[float, float, float, float],
    now: float,
) -> tuple[bool, float]:
    """Open on the trigger; close only after the pointer leaves for 1 s."""
    over_trigger = point_in_rect(*pointer, trigger_rect)
    over_panel = is_open and point_in_rect(*pointer, panel_rect)
    if over_trigger or over_panel:
        return True, now
    if is_open and now - last_hover < HIDE_DELAY_SECONDS:
        return True, last_hover
    return False, last_hover


def screen_mapping(hwnd: int) -> _ScreenMapping:
    """Return the Qt logical <-> Win32 physical mapping for ``hwnd``'s monitor."""
    monitor = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    info = MONITORINFOEX()
    info.cbSize = ctypes.sizeof(MONITORINFOEX)
    if monitor and user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        bounds = info.rcMonitor
        screen = _screen_for_monitor(
            info.szDevice,
            bounds.right - bounds.left,
            bounds.bottom - bounds.top,
            (bounds.left, bounds.top),
        )
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        if screen is not None:
            factor = screen.devicePixelRatio() or 1.0
            origin = screen.geometry()
            return _ScreenMapping(
                factor,
                (origin.x(), origin.y()),
                (bounds.left, bounds.top),
            )
        return _ScreenMapping(
            1.0,
            (0.0, 0.0),
            (float(bounds.left), float(bounds.top)),
        )
    return _ScreenMapping(1.0, (0.0, 0.0), (0.0, 0.0))


def _screen_for_monitor(
    device: str,
    physical_width: int,
    physical_height: int,
    physical_origin: tuple[int, int],
) -> QScreen | None:
    """Find the Qt screen showing a physical monitor.

    ``QScreen.name()`` is the monitor's EDID model name, not the GDI device
    name from ``MONITORINFOEX``, so fall back to a physical-size match and
    break ties by the nearest logical origin.
    """
    screens = QGuiApplication.screens()
    for candidate in screens:
        if candidate.name().casefold() == device.casefold():
            return candidate

    best: QScreen | None = None
    best_score: float | None = None
    for candidate in screens:
        factor = candidate.devicePixelRatio() or 1.0
        geometry = candidate.geometry()
        if (
            round(geometry.width() * factor) != physical_width
            or round(geometry.height() * factor) != physical_height
        ):
            continue
        score = (geometry.x() - physical_origin[0]) ** 2 + (
            geometry.y() - physical_origin[1]
        ) ** 2
        if best_score is None or score < best_score:
            best = candidate
            best_score = score
    return best


def is_fullscreen_window(hwnd: int, window_rect: wintypes.RECT) -> bool:
    """Recognize both maximized windows and borderless monitor-sized windows."""
    if user32.IsZoomed(hwnd):
        return True

    monitor = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    info = MONITORINFOEX()
    info.cbSize = ctypes.sizeof(MONITORINFOEX)
    if not monitor or not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        return False

    bounds = info.rcMonitor
    tolerance = 3
    return all(
        (
            abs(window_rect.left - bounds.left) <= tolerance,
            abs(window_rect.top - bounds.top) <= tolerance,
            abs(window_rect.right - bounds.right) <= tolerance,
            abs(window_rect.bottom - bounds.bottom) <= tolerance,
        )
    )


def covers_monitor(hwnd: int, window_rect: wintypes.RECT) -> bool:
    """Real fullscreen, where no title bar is left. A maximized window still has one."""
    return not user32.IsZoomed(hwnd) and is_fullscreen_window(hwnd, window_rect)


def list_windows() -> list[tuple[int, str]]:
    """Return ``(hwnd, title)`` for every visible titled top-level window."""
    results: list[tuple[int, str]] = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback_type
    def collect(hwnd: int, unused: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                results.append((hwnd, buffer.value))
        return True

    user32.EnumWindows(collect, 0)
    return results


def foreground_window() -> tuple[int, str] | None:
    """The window that currently has focus, or ``None`` when there is none."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None

    length = user32.GetWindowTextLengthW(hwnd)
    if not length:
        return None

    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return hwnd, buffer.value


def select_window(
    windows: list[tuple[int, str]], title: str, handle: int | None = None
) -> tuple[int, str]:
    """Pick the target window: by handle first, then exact title, then substring.

    Handles are what the picker has, and they are unambiguous -- two windows can
    share a title ("League of Legends" is a prefix of the client's own window),
    which is why matching on a substring alone used to fail.
    """
    if handle is not None:
        for hwnd, window_title in windows:
            if hwnd == handle:
                return hwnd, window_title

    folded = title.casefold()
    exact = [(hwnd, t) for hwnd, t in windows if t.casefold() == folded]
    if len(exact) == 1:
        return exact[0]

    matches = [(hwnd, t) for hwnd, t in windows if folded in t.casefold()]
    if len(matches) == 1:
        return matches[0]

    if not matches:
        raise RuntimeError(f"No window titled {title!r} is open any more.")

    names = ", ".join(repr(window_title) for _, window_title in matches)
    raise RuntimeError(
        f"{len(matches)} windows match {title!r} ({names}). Pick one from the list."
    )


def find_window(title: str) -> tuple[int, str]:
    """Find a visible window by title (exact match preferred over substring)."""
    return select_window(list_windows(), title)


def client_area(
    hwnd: int, mapping: _ScreenMapping | None = None
) -> tuple[float, float, float, float] | None:
    """Return the client rect of ``hwnd`` as ``(x, y, width, height)`` in Qt units.

    Not rounded: at 125% or 150% a window rarely starts or ends on a whole Qt unit.
    """
    rect = wintypes.RECT()
    origin = wintypes.POINT(0, 0)
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    if not user32.ClientToScreen(hwnd, ctypes.byref(origin)):
        return None
    mapper = mapping or screen_mapping(hwnd)
    left, top = mapper.point(origin.x, origin.y)
    width = mapper.length(rect.right - rect.left)
    height = mapper.length(rect.bottom - rect.top)
    return left, top, width, height


def fitted_picture(area: QRectF, aspect: float) -> QRectF:
    """The largest picture of this shape in ``area``, centred, as video players show it."""
    width = min(area.width(), area.height() * aspect)
    height = width / aspect
    return QRectF(
        area.left() + (area.width() - width) / 2,
        area.top() + (area.height() - height) / 2,
        width,
        height,
    )


def move_stroke(stroke: Stroke, old: QRectF, new: QRectF) -> None:
    """Keep a stroke on the same spot of the picture when the picture moves."""
    scale_x = new.width() / old.width()
    scale_y = new.height() / old.height()
    points = stroke["points"]
    for index in range(0, len(points), 2):
        points[index] = new.left() + (points[index] - old.left()) * scale_x
        points[index + 1] = new.top() + (points[index + 1] - old.top()) * scale_y
    stroke["width"] *= (scale_x + scale_y) / 2


def distance_to_segment(
    px: float, py: float, ax: float, ay: float, bx: float, by: float
) -> float:
    """Shortest distance from a point to the segment ``a``-``b``."""
    dx, dy = bx - ax, by - ay
    length_sq = dx * dx + dy * dy
    if length_sq:
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length_sq))
    else:
        t = 0.0
    return ((px - (ax + t * dx)) ** 2 + (py - (ay + t * dy)) ** 2) ** 0.5


def near_stroke(stroke: Stroke, x: float, y: float, radius: float) -> bool:
    """Return whether ``(x, y)`` is within ``radius`` of a stroke's geometry."""
    points = stroke["points"]
    pairs = list(zip(points[::2], points[1::2], strict=False))
    limit = radius + stroke["width"] / 2
    if len(pairs) == 1:
        return ((x - pairs[0][0]) ** 2 + (y - pairs[0][1]) ** 2) ** 0.5 <= limit
    return any(
        distance_to_segment(x, y, *start, *end) <= limit
        for start, end in zip(pairs, pairs[1:], strict=False)
    )


def _install_undo_shortcut(widget: QWidget, callback: Callable[[], None]) -> None:
    shortcut = QShortcut(QKeySequence.StandardKey.Undo, widget)
    shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
    shortcut.activated.connect(lambda: callback())


class TelestratorOverlay(QWidget):
    """Transparent drawing surface mirrored onto a Discord stream popout."""

    closed = Signal()

    def __init__(
        self,
        publisher: StrokePublisher,
        target_title: str,
        top_inset: int = 0,
        stream_aspect: float = 16 / 9,
        parent: QWidget | None = None,
        target_handle: int | None = None,
        settings: AppSettings | None = None,
    ) -> None:
        super().__init__(parent)
        if top_inset < 0:
            raise ValueError("top_inset must be non-negative")
        if stream_aspect <= 0:
            raise ValueError("stream_aspect must be positive")

        self._publisher = publisher
        self._target_title = target_title
        self._target_handle = target_handle
        self._top_inset = top_inset
        self._stream_aspect = stream_aspect
        self._target: int | None = None
        self._settings = settings
        self._target_rect: QRect | None = None

        self._colour = "Red"
        self._size_name = "M"
        self._tool = "pen"
        self._strokes: list[Stroke] = []
        self._undo_stack: list[tuple[str, Any]] = []
        self._active_stroke: Stroke | None = None
        # Finished strokes are cached into a pixmap. Repainting every stroke on
        # every mouse sample is what made fast writing lag behind the pointer;
        # the cache turns a move into one blit plus the stroke in progress.
        self._stroke_cache: QPixmap | None = None
        self._cache_valid = False
        self._status_until = 0.0
        self._last_erase_at: tuple[float, float] | None = None
        # Where the picture can be, from the canvas's top left corner. It is larger than
        # the canvas when the toolbar covers the top of the window.
        self._picture_area: QRectF | None = None
        # The box the user set by hand, for each window size: fullscreen and back again
        # must not lose it.
        self._manual_boxes: dict[tuple[int, int], QRectF] = {}
        self._calibrate_rect: QRectF | None = None
        self._calibrate_drag: dict[str, Any] | None = None

        self._showing = False
        self._toolbar_visible = False
        self._trigger_visible = False
        self._panel_open = False
        self._last_panel_hover = 0.0
        self._last_geometry: tuple[Any, ...] | None = None
        self._closed = False
        self._started = False
        self._hotkey_ok = False
        self._hotkey_filter: _HotkeyFilter | None = None
        self._comms_window: CommsWindow | None = None
        self._message_popup: MessagePopup | None = None
        self._messages: list[dict[str, Any]] = []
        self._message_ids: set[object] = set()
        self._peers: list[dict[str, str]] = []
        self._unread = 0
        self._comms_positioned = False

        self.setWindowTitle("LeagueCastAssist Telestrator")
        self.setWindowFlags(WINDOW_FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._capture = _CaptureSurface(self)
        self._toolbar = _TelestratorToolbar(self)
        self._trigger = _ControlsTrigger(self)

        self._drawing_hwnd = int(self.winId())
        self._capture_hwnd = int(self._capture.winId())
        self._toolbar_hwnd = int(self._toolbar.winId())
        self._trigger_hwnd = int(self._trigger.winId())

        self._follow_timer = QTimer(self)
        self._follow_timer.setInterval(FOLLOW_INTERVAL_MS)
        self._follow_timer.timeout.connect(self._follow_target)

        self._network_timer = QTimer(self)
        self._network_timer.setInterval(NETWORK_INTERVAL_MS)
        self._network_timer.timeout.connect(self._network_tick)

        _install_undo_shortcut(self, self.undo)
        self._refresh_button_styles()

    # ── lifecycle ──────────────────────────────────────────────────────────
    def start(self) -> None:
        """Attach to the target window and begin following/publishing.

        Raises ``RuntimeError`` when no single visible window matches
        ``target_title``.
        """
        if self._started:
            return
        target, title = select_window(
            list_windows(), self._target_title, self._target_handle
        )
        self._target = target
        self._started = True
        LOGGER.info("Overlay attached to: %s", title)

        self._follow_timer.start(FOLLOW_INTERVAL_MS)
        self._network_timer.start(NETWORK_INTERVAL_MS)
        self._install_hotkey()
        QTimer.singleShot(0, self._focus_target)
        self._follow_target()

    def _install_hotkey(self) -> None:
        """Register Ctrl+Alt+D (draw/click-through) and Ctrl+Alt+M (messages)."""
        if self._hotkey_ok:
            return

        callbacks: dict[int, Callable[[], None]] = {}
        if user32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_ALT, ord("D")):
            callbacks[HOTKEY_ID] = self.toggle_interact
        else:
            LOGGER.warning("Ctrl+Alt+D is already taken; use the Draw button instead")

        if user32.RegisterHotKey(None, HOTKEY_CHAT_ID, MOD_CONTROL | MOD_ALT, ord("M")):
            callbacks[HOTKEY_CHAT_ID] = self.toggle_comms
        else:
            LOGGER.warning("Ctrl+Alt+M is already taken; use the Messages button instead")

        if not callbacks:
            return

        self._hotkey_ok = True
        self._hotkey_filter = _HotkeyFilter(callbacks)
        application = QGuiApplication.instance()
        if application is not None:
            application.installNativeEventFilter(self._hotkey_filter)
        LOGGER.info(
            "Hotkeys registered: Ctrl+Alt+D drawing / click-through, "
            "Ctrl+Alt+M room messages"
        )

    def _remove_hotkey(self) -> None:
        if self._hotkey_ok:
            user32.UnregisterHotKey(None, HOTKEY_ID)
            user32.UnregisterHotKey(None, HOTKEY_CHAT_ID)
            self._hotkey_ok = False
        if self._hotkey_filter is not None:
            application = QGuiApplication.instance()
            if application is not None:
                application.removeNativeEventFilter(self._hotkey_filter)
            self._hotkey_filter = None

    def toggle_interact(self) -> None:
        """Ctrl+Alt+D: draw <-> click-through, without needing the toolbar."""
        if self._tool == "interact":
            self.set_tool("pen")
            self._show_status("Drawing on — Ctrl+Alt+D to click through", 5.0)
        else:
            self.set_tool("interact")
            self._show_status(
                "Click-through on — Ctrl+Alt+D or the Draw button to come back", 8.0
            )

    def toggle_comms(self) -> None:
        """Ctrl+Alt+M: show or hide the room-message panel over the target."""
        if self._comms_window is not None and self._comms_window.isVisible():
            self._comms_window.hide()
            return
        self._open_comms_window(activate=True)

    def apply_message_settings(self, settings: AppSettings) -> None:
        """Adopt new notification choices while the overlay is already open."""
        self._settings = settings
        if self._comms_window is not None:
            self._comms_window.set_capture_hidden(
                settings.telestrator.message_hide_from_capture
            )
        if self._message_popup is not None:
            self._message_popup.set_capture_hidden(
                settings.telestrator.message_hide_from_capture
            )

    def closeEvent(self, event: QCloseEvent) -> None:
        self._closed = True
        self._follow_timer.stop()
        self._network_timer.stop()
        self._remove_hotkey()
        if self._comms_window is not None:
            self._comms_window.force_close()
            self._comms_window = None
        if self._message_popup is not None:
            self._message_popup.close()
            self._message_popup = None
        for window in (self._capture, self._toolbar, self._trigger):
            window.close()
        event.accept()
        super().closeEvent(event)

    def _shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._follow_timer.stop()
        self._network_timer.stop()
        self._remove_hotkey()
        if self._comms_window is not None:
            self._comms_window.force_close()
            self._comms_window = None
        if self._message_popup is not None:
            self._message_popup.close()
            self._message_popup = None
        self._hide_all()
        self.closed.emit()
        self.close()

    # ── drawing model ──────────────────────────────────────────────────────
    def _area(self) -> QRectF:
        if self._picture_area is not None:
            return self._picture_area
        return QRectF(0, 0, max(1, self.width()), max(1, self.height()))

    def _area_size(self) -> tuple[int, int]:
        area = self._area()
        return round(area.width()), round(area.height())

    def _manual_box(self) -> QRectF | None:
        """The box set by hand for this window size, on the canvas."""
        box = self._manual_boxes.get(self._area_size())
        return None if box is None else box.translated(self._area().topLeft())

    def _picture(self) -> QRectF:
        return self._manual_box() or fitted_picture(self._area(), self._stream_aspect)

    def current_viewport(self) -> tuple[float, float, float, float]:
        """Return the video rectangle on the canvas as ``(x, y, w, h)``."""
        picture = self._picture()
        return picture.left(), picture.top(), picture.width(), picture.height()

    def _set_picture_area(self, area: QRectF) -> None:
        """The window moved or changed size: what was drawn stays on its spot."""
        if area == self._picture_area:
            return
        old, had_box, size = self._picture(), self._manual_box() is not None, self._area_size()
        first = self._picture_area is None
        self._picture_area = QRectF(area)
        new = self._picture()
        if first or new == old:
            return

        strokes = {id(stroke): stroke for stroke in self._strokes}
        for action, payload in self._undo_stack:
            if action == "draw":
                strokes[id(payload)] = payload
            else:  # erase keeps the place of each stroke too
                for item in payload:
                    stroke = item[1] if action == "erase" else item
                    strokes[id(stroke)] = stroke
        for stroke in strokes.values():
            move_stroke(stroke, old, new)
        self._last_erase_at = None
        self._calibrate_drag = None
        self._calibrate_rect = QRectF(new) if self._tool == "calibrate" else None
        self._invalidate_strokes()
        if had_box and self._area_size() != size and self._manual_box() is None:
            self._show_status(
                "The window has a new size, so the drawing area is automatic again. "
                "Press Calibrate if it is off",
                8.0,
            )
        self._refresh_button_styles()

    def projected_strokes(self) -> list[dict[str, Any]]:
        """Convert local canvas coordinates into the 1920x1080 relay canvas."""
        view_x, view_y, view_w, view_h = self.current_viewport()
        scale_x = 1920 / view_w
        scale_y = 1080 / view_h
        width_scale = (scale_x + scale_y) / 2

        projected: list[dict[str, Any]] = []
        for stroke in self._strokes:
            original = stroke["points"]
            converted: list[float] = []
            for index in range(0, len(original), 2):
                new_x = (original[index] - view_x) * scale_x
                new_y = (original[index + 1] - view_y) * scale_y
                converted.extend((round(new_x, 2), round(new_y, 2)))

            projected.append(
                {
                    "points": converted,
                    "colour": stroke["colour"],
                    "width": round(
                        max(1.0, min(50.0, stroke["width"] * width_scale)),
                        2,
                    ),
                }
            )
        return projected

    def undo(self) -> None:
        if not self._undo_stack:
            return
        action, payload = self._undo_stack.pop()
        if action == "draw":
            if payload in self._strokes:
                self._strokes.remove(payload)
        elif action == "erase":
            for index, stroke in sorted(payload, key=lambda item: item[0]):
                self._strokes.insert(index, stroke)
        elif action == "clear":
            self._strokes = list(payload)
        self._invalidate_strokes()

    def clear_all(self) -> None:
        """Wipe the board (undoable), e.g. when a point is finished."""
        if not self._strokes:
            return
        self._undo_stack.append(("clear", list(self._strokes)))
        self._strokes = []
        self._active_stroke = None
        self._last_erase_at = None
        self._invalidate_strokes()
        self._show_status("Cleared — Ctrl+Z brings it back")

    # ── highlight / status ─────────────────────────────────────────────────
    def _show_status(self, text: str, seconds: float = 4.0) -> None:
        """Show a transient toolbar hint without the network tick overwriting it."""
        self._status_until = time.monotonic() + seconds
        self._toolbar.set_status(text)

    def _invalidate_strokes(self) -> None:
        self._cache_valid = False
        self.update()

    def select_colour(self, name: str) -> None:
        self._colour = name
        self.set_tool("pen")

    def select_size(self, name: str) -> None:
        self._size_name = name
        self._refresh_button_styles()

    def set_tool(self, name: str) -> None:
        self._tool = name
        if name == "calibrate":
            # Start from whatever the drawing area is right now, so the handles
            # are already on the box the user is looking at.
            view_x, view_y, view_w, view_h = self.current_viewport()
            self._calibrate_rect = QRectF(view_x, view_y, view_w, view_h)
            self._calibrate_drag = None
            self._show_status(
                "Drag the corners of the blue box to fit the video, then press Draw", 10.0
            )
            LOGGER.info("Calibration: drag the box handles to fit the video.")
        self._apply_capture_style()
        self._refresh_button_styles()
        self.update()

    def use_auto_mapping(self) -> None:
        self._manual_boxes.pop(self._area_size(), None)
        self._calibrate_rect = None
        self._calibrate_drag = None
        self.set_tool("pen")
        LOGGER.info("Automatic aspect-ratio mapping enabled.")

    # ── mouse input (forwarded by the capture surface) ─────────────────────
    def mouse_down(self, point: QPoint | QPointF) -> None:
        x, y = point.x(), point.y()
        if self._tool == "calibrate":
            if self._calibrate_rect is None:
                view_x, view_y, view_w, view_h = self.current_viewport()
                self._calibrate_rect = QRectF(view_x, view_y, view_w, view_h)

            target = calibration_target(float(x), float(y), self._calibrate_rect)
            if target is None:
                self._show_status("Grab one of the blue box's corners or edges", 5.0)
                return

            self._calibrate_drag = {
                "target": target,
                "start": (float(x), float(y)),
                "rect": QRectF(self._calibrate_rect),
            }
            return

        if self._tool == "pen":
            stroke: Stroke = {
                "points": [x, y],
                "colour": COLOURS[self._colour],
                "width": BRUSH_SIZES[self._size_name],
            }
            self._active_stroke = stroke
            self._strokes.append(stroke)
            self._invalidate_strokes()
        elif self._tool == "eraser":
            self._last_erase_at = (x, y)
            self._erase_between(self._last_erase_at, self._last_erase_at)

    def mouse_move(self, point: QPoint | QPointF) -> None:
        x, y = point.x(), point.y()

        if self._tool == "calibrate":
            if self._calibrate_drag is not None:
                drag = self._calibrate_drag
                start_x, start_y = drag["start"]
                area = self._area()  # its top can be under the toolbar
                rect = dragged_rect(
                    drag["rect"].translated(-area.topLeft()),
                    drag["target"],
                    x - start_x,
                    y - start_y,
                    area.width(),
                    area.height(),
                )
                self._calibrate_rect = rect.translated(area.topLeft())
                self.update()
                return

            return

        if self._tool == "pen" and self._active_stroke is not None:
            self._active_stroke["points"].extend((x, y))
            self.update()
        elif self._tool == "eraser" and self._last_erase_at is not None:
            current = (x, y)
            self._erase_between(self._last_erase_at, current)
            self._last_erase_at = current

    def mouse_hover(self, point: QPoint | QPointF) -> None:
        """Without a button held: show what a drag of the calibration box would do."""
        if self._tool != "calibrate" or self._calibrate_rect is None:
            return
        target = calibration_target(point.x(), point.y(), self._calibrate_rect)
        self._capture.setCursor(
            CALIBRATE_CURSORS.get(target or "", Qt.CursorShape.CrossCursor)
        )

    def mouse_up(self) -> None:
        if self._tool == "calibrate" and self._calibrate_drag is not None:
            self._calibrate_drag = None
            if self._calibrate_rect is not None:
                area = self._area()
                box = snapped_rect(
                    self._calibrate_rect.translated(-area.topLeft()),
                    area.width(),
                    area.height(),
                )
                self._manual_boxes[self._area_size()] = box
                snapped = self._calibrate_rect = box.translated(area.topLeft())
                self._refresh_button_styles()
                self._show_status(
                    "Drawing area set — adjust again, or press Draw to keep drawing", 6.0
                )
                LOGGER.info(
                    "Calibrated video: x=%s y=%s w=%s h=%s",
                    round(snapped.left()),
                    round(snapped.top()),
                    round(snapped.width()),
                    round(snapped.height()),
                )
            self.update()
            return

        if self._active_stroke is not None:
            self._undo_stack.append(("draw", self._active_stroke))
            self._active_stroke = None
            # Fold the finished stroke into the pixmap cache.
            self._invalidate_strokes()
        self._last_erase_at = None

    def _erase_between(
        self, start: tuple[float, float], end: tuple[float, float]
    ) -> None:
        # Sample the drag path so quickly moving the eraser doesn't skip lines.
        dx = end[0] - start[0]
        dy = end[1] - start[1]
        steps = max(1, int(max(abs(dx), abs(dy)) / 4))
        removed: list[tuple[int, Stroke]] = []
        for index, stroke in enumerate(self._strokes):
            if any(
                near_stroke(
                    stroke,
                    start[0] + dx * step / steps,
                    start[1] + dy * step / steps,
                    9,
                )
                for step in range(steps + 1)
            ):
                removed.append((index, stroke))
        if removed:
            for index, _stroke in reversed(removed):
                self._strokes.pop(index)
            self._undo_stack.append(("erase", removed))
            self._invalidate_strokes()

    # ── painting ───────────────────────────────────────────────────────────
    def _cached_pixel_size(self) -> QSize:
        ratio = self.devicePixelRatioF()
        return QSize(int(self.width() * ratio), int(self.height() * ratio))

    def _rebuild_stroke_cache(self) -> None:
        """Bake every finished stroke into an offscreen pixmap."""
        size = self._cached_pixel_size()
        if size.width() <= 0 or size.height() <= 0:
            self._stroke_cache = None
            self._cache_valid = False
            return

        pixmap = QPixmap(size)
        pixmap.fill(Qt.GlobalColor.transparent)
        pixmap.setDevicePixelRatio(self.devicePixelRatioF())

        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        for stroke in self._strokes:
            if stroke is self._active_stroke:
                continue
            self._paint_stroke(painter, stroke)
        painter.end()

        self._stroke_cache = pixmap
        self._cache_valid = True

    @staticmethod
    def _paint_stroke(painter: QPainter, stroke: Stroke) -> None:
        points = stroke["points"]
        colour = QColor(stroke["colour"])
        if len(points) == 2:
            radius = stroke["width"] / 2
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(colour)
            painter.drawEllipse(
                QRectF(
                    points[0] - radius,
                    points[1] - radius,
                    radius * 2,
                    radius * 2,
                )
            )
            return

        pen = QPen(colour, stroke["width"])
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        path = QPainterPath(QPointF(points[0], points[1]))
        for index in range(2, len(points), 2):
            path.lineTo(points[index], points[index + 1])
        painter.drawPath(path)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 0))
        painter.setCompositionMode(
            QPainter.CompositionMode.CompositionMode_SourceOver
        )

        if (
            not self._cache_valid
            or self._stroke_cache is None
            or self._stroke_cache.size() != self._cached_pixel_size()
        ):
            self._rebuild_stroke_cache()

        if self._stroke_cache is not None:
            painter.drawPixmap(0, 0, self._stroke_cache)

        if self._active_stroke is not None:
            self._paint_stroke(painter, self._active_stroke)

        if self._tool == "calibrate":
            if self._calibrate_rect is not None:
                box = QRectF(self._calibrate_rect)
            else:
                view_x, view_y, view_w, view_h = self.current_viewport()
                box = QRectF(view_x, view_y, view_w, view_h)

            pen = QPen(QColor(UI_BLUE), 2, Qt.PenStyle.DashLine)
            pen.setDashPattern([6.0, 4.0])
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(box)

            # Eight grab handles: four corners, four edge midpoints.
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(UI_BLUE))
            for px, py in (
                (box.left(), box.top()),
                (box.right(), box.top()),
                (box.left(), box.bottom()),
                (box.right(), box.bottom()),
                (box.center().x(), box.top()),
                (box.center().x(), box.bottom()),
                (box.left(), box.center().y()),
                (box.right(), box.center().y()),
            ):
                painter.drawRect(
                    QRectF(
                        px - CALIBRATE_HANDLE,
                        py - CALIBRATE_HANDLE,
                        CALIBRATE_HANDLE * 2,
                        CALIBRATE_HANDLE * 2,
                    )
                )

        painter.end()

    # ── Win32 window plumbing ──────────────────────────────────────────────
    def _apply_transparency(self) -> None:
        """Re-apply the layered/click-through styles after the window is shown."""
        style = user32.GetWindowLongW(self._drawing_hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(
            self._drawing_hwnd,
            GWL_EXSTYLE,
            style | WS_EX_LAYERED | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT,
        )

    def _apply_capture_style(self) -> None:
        """Interact mode makes the capture layer click-through."""
        style = user32.GetWindowLongW(self._capture_hwnd, GWL_EXSTYLE)
        if self._tool == "interact":
            style |= WS_EX_TRANSPARENT
            self._capture.setCursor(Qt.CursorShape.ArrowCursor)
        else:
            style &= ~WS_EX_TRANSPARENT
            self._capture.setCursor(Qt.CursorShape.CrossCursor)
        user32.SetWindowLongW(self._capture_hwnd, GWL_EXSTYLE, style)

    def _focus_target(self) -> None:
        target = self._target
        if target is None or not user32.IsWindow(target):
            return
        if user32.IsIconic(target):
            user32.ShowWindow(target, SW_RESTORE)
        if user32.SetForegroundWindow(target):
            LOGGER.info("Stream popout brought to the foreground.")
        else:
            LOGGER.warning(
                "Windows prevented automatic focus. Click the stream window once."
            )

    def _allowed_hwnds(self) -> set[int]:
        handles = {
            self._drawing_hwnd,
            self._capture_hwnd,
            self._toolbar_hwnd,
            self._trigger_hwnd,
        }
        if self._target is not None:
            handles.add(self._target)
        if self._comms_window is not None:
            handles.add(int(self._comms_window.winId()))
        if self._message_popup is not None and self._message_popup.isVisible():
            handles.add(int(self._message_popup.winId()))
        return handles

    # ── 100 ms follow loop ─────────────────────────────────────────────────
    def _follow_target(self) -> None:
        if self._closed:
            return
        target = self._target
        if target is None or not user32.IsWindow(target):
            LOGGER.info("Stream popout closed; exiting.")
            self._shutdown()
            return

        mapping = screen_mapping(target)
        geometry = client_area(target, mapping)
        foreground = user32.GetForegroundWindow()
        if (
            user32.IsIconic(target)
            or foreground not in self._allowed_hwnds()
            or geometry is None
            or geometry[2] <= 0
            or geometry[3] <= self._top_inset + TOOLBAR_HEIGHT
        ):
            self._hide_all()
            return

        left, top, area_w, area_h = geometry
        x, y = round(left), round(top)
        width, height = round(left + area_w) - x, round(top + area_h) - y
        outer_rect = wintypes.RECT()
        user32.GetWindowRect(target, ctypes.byref(outer_rect))
        fullscreen = is_fullscreen_window(target, outer_rect)
        outer_top = int(
            round(mapping.point(outer_rect.left, outer_rect.top)[1])
        )
        can_float_above = not fullscreen and outer_top >= TOOLBAR_HEIGHT + 6
        internal_bar = not fullscreen and not can_float_above
        # A window in fullscreen shows the picture everywhere: there is no title bar.
        inset = 0 if covers_monitor(target, outer_rect) else self._top_inset
        drawing_y = y + inset + (TOOLBAR_HEIGHT if internal_bar else 0)
        drawing_height = height - (drawing_y - y)
        # The toolbar covers a part of the picture; it does not make the picture smaller.
        picture_area = QRectF(left - x, top + inset - drawing_y, area_w, area_h - inset)
        self._target_rect = QRect(x, drawing_y, width, drawing_height)

        if fullscreen:
            trigger_w = min(EXPAND_WIDTH, width)
            trigger_x = x + width - trigger_w - min(EXPAND_MARGIN, width // 2)
            trigger_y = drawing_y + 4
            trigger_rect = (trigger_x, trigger_y, trigger_w, EXPAND_HEIGHT)
            max_panel = width - min(2 * EXPAND_MARGIN, width - 1)
            panel_width = max(
                1,
                min(max_panel, self._toolbar.controls_width() + 16),
            )
            bar_x = x + width - panel_width - min(EXPAND_MARGIN, width // 2)
            bar_y = trigger_y + EXPAND_HEIGHT + PANEL_GAP
        else:
            trigger_rect = (x, drawing_y, EXPAND_WIDTH, EXPAND_HEIGHT)
            bar_x = x
            bar_y = (
                outer_top - TOOLBAR_HEIGHT
                if can_float_above
                else y + inset
            )
            panel_width = width

        panel_rect = (bar_x, bar_y, panel_width, TOOLBAR_HEIGHT)
        updated = (
            x,
            drawing_y,
            width,
            drawing_height,
            bar_x,
            bar_y,
            panel_width,
            trigger_rect,
            fullscreen,
        )
        if updated != self._last_geometry:
            self._toolbar.setGeometry(
                bar_x, bar_y, panel_width, TOOLBAR_HEIGHT
            )
            self._trigger.setGeometry(*trigger_rect)
            self.setGeometry(x, drawing_y, width, drawing_height)
            self._capture.setGeometry(x, drawing_y, width, drawing_height)
            self._last_geometry = updated
        self._set_picture_area(picture_area)

        if not self._showing:
            self.show()
            self._capture.show()
            self._capture.raise_()
            self._apply_transparency()
            self._apply_capture_style()
            self._showing = True

        if fullscreen:
            if not self._trigger_visible:
                self._trigger.show()
                self._trigger_visible = True

            pointer = wintypes.POINT(-10000, -10000)
            user32.GetCursorPos(ctypes.byref(pointer))
            pointer_x, pointer_y = mapping.point(pointer.x, pointer.y)
            self._panel_open, self._last_panel_hover = panel_hover_state(
                self._panel_open,
                self._last_panel_hover,
                (pointer_x, pointer_y),
                trigger_rect,
                panel_rect,
                time.monotonic(),
            )

            # While clicking through, keep the panel up: it is the only visible
            # way back, and a game window that takes focus can cover the trigger.
            sticky = self._tool == "interact"
            if (self._panel_open or sticky) and not self._toolbar_visible:
                self._toolbar.show()
                self._toolbar_visible = True
            elif not self._panel_open and not sticky and self._toolbar_visible:
                self._toolbar.hide()
                self._toolbar_visible = False

            # Keep the hover target visible above the input-capture layer.
            if self._toolbar_visible:
                self._toolbar.raise_()
            if self._trigger_visible:
                self._trigger.raise_()
        else:
            self._panel_open = False
            self._last_panel_hover = 0.0
            if self._trigger_visible:
                self._trigger.hide()
                self._trigger_visible = False
            if not self._toolbar_visible:
                self._toolbar.show()
                self._toolbar_visible = True
            self._toolbar.raise_()

    def _hide_all(self) -> None:
        if not self._showing:
            return
        self._toolbar.hide()
        self._trigger.hide()
        self._capture.hide()
        self.hide()
        self._showing = False
        self._toolbar_visible = False
        self._trigger_visible = False
        self._panel_open = False
        self._last_panel_hover = 0.0
        if self._message_popup is not None:
            self._message_popup.hide()

    # ── room messages ──────────────────────────────────────────────────────
    def _open_comms_window(self, activate: bool = True) -> None:
        if self._comms_window is None:
            self._comms_window = CommsWindow(self)
            self._comms_window.panel.send_requested.connect(self._send_message)
            self._comms_window.panel.add_history(self._messages)
        if self._settings is not None:
            self._comms_window.set_capture_hidden(
                self._settings.telestrator.message_hide_from_capture
            )
        if not self._comms_positioned:
            target = self._target_rect or self.geometry()
            corner = (
                self._settings.telestrator.message_popup_corner
                if self._settings is not None
                else "top-right"
            )
            rect = popup_rect(target, QSize(430, 560), corner, 24)
            self._comms_window.move(rect.topLeft())
            self._comms_positioned = True
        self._sync_comms_state()
        self._comms_window.open(activate=activate)
        if activate:
            self._unread = 0
            self._update_messages_button()

    def _send_message(self, text: str, recipient: str) -> None:
        if self._publisher.send_chat(text, recipient):
            self._show_status("Message sent", 2.0)
        else:
            self._show_status("Not connected — message not sent", 4.0)

    def _sync_comms_state(self) -> None:
        connected = bool(getattr(self._publisher, "connected", False))
        name = getattr(self._publisher, "assigned_name", "")
        if self._comms_window is None:
            return
        self._comms_window.panel.set_connected(connected, name)
        self._comms_window.panel.set_peers(self._peers)

    def _process_comms_events(self) -> None:
        for event in self._publisher.drain_events():
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "presence":
                peers = event.get("peers")
                if isinstance(peers, list):
                    self._peers = [
                        peer
                        for peer in peers
                        if isinstance(peer, dict) and isinstance(peer.get("name"), str)
                    ]
                    if self._comms_window is not None:
                        self._comms_window.panel.set_peers(self._peers)
            elif kind == "chat_history":
                messages = event.get("messages")
                if isinstance(messages, list):
                    for message in messages:
                        self._record_message(message, notify=False)
            elif kind == "chat":
                self._record_message(event, notify=True)

    def _record_message(self, message: dict[str, Any], *, notify: bool) -> None:
        if not isinstance(message, dict):
            return
        text = message.get("text")
        sender = message.get("sender")
        if not isinstance(text, str) or not isinstance(sender, str):
            return

        message_id = message.get("id")
        if message_id is not None:
            if message_id in self._message_ids:
                return
            self._message_ids.add(message_id)
        self._messages.append(message)
        del self._messages[:-250]

        if self._comms_window is not None:
            self._comms_window.panel.add_message(message)

        own = sender == getattr(self._publisher, "assigned_name", "")
        if not notify or own:
            return

        self._unread += 1
        self._update_messages_button()
        self._display_message(message)

    def _display_message(self, message: dict[str, Any]) -> None:
        settings = self._settings.telestrator if self._settings is not None else None
        mode = settings.message_display if settings is not None else "corner"
        if mode in ("corner", "both"):
            self._show_message_popup(message)
        if mode in ("window", "both"):
            self._open_comms_window(activate=False)

    def _show_message_popup(self, message: dict[str, Any]) -> None:
        if self._message_popup is None:
            self._message_popup = MessagePopup(self)
            self._message_popup.activated.connect(self._open_comms_window)

        settings = self._settings.telestrator if self._settings is not None else None
        target = self._target_rect or self.geometry()
        self._message_popup.push(
            message,
            target=target,
            corner=settings.message_popup_corner if settings is not None else "top-right",
            seconds=settings.message_popup_seconds if settings is not None else 8,
            capture_hidden=(
                settings.message_hide_from_capture if settings is not None else True
            ),
        )

    def _update_messages_button(self) -> None:
        button = self._toolbar.buttons.get("messages")
        if button is None:
            return
        button.setText("Messages" if not self._unread else f"Messages ({self._unread})")

    # ── 50 ms publish loop ─────────────────────────────────────────────────
    def _network_tick(self) -> None:
        self._process_comms_events()

        for generation in self._publisher.drain_clears():
            self._strokes.clear()
            self._undo_stack.clear()
            self._active_stroke = None
            self._last_erase_at = None
            self._invalidate_strokes()
            self._publisher.clear_completed(generation)

        width = self.width()
        height = self.height()
        # Only publish once the surface is actually on screen and positioned over
        # the target: before the first focus there is no meaningful viewport, and
        # a hidden overlay still has its previous geometry (or the 640x480 default).
        if self.isVisible() and width > 1 and height > 1:
            self._publisher.publish(self.projected_strokes(), 1920, 1080)

        error = getattr(self._publisher, "last_error", "")
        if time.monotonic() < self._status_until:
            # A hint from calibrate/clear is still fresh; leave it up.
            pass
        elif error:
            # e.g. "too many strokes": the capture no longer matches this canvas.
            self._toolbar.set_status(error, error=True)
        elif not self._publisher.connected:
            if getattr(self._publisher, "assigned_name", ""):
                self._toolbar.set_status("Connection lost, trying again…", error=True)
            else:
                self._toolbar.set_status("Connecting…")
        else:
            self._toolbar.set_status(f"You are {self._publisher.assigned_name}")

    # ── toolbar styling ────────────────────────────────────────────────────
    def _refresh_button_styles(self) -> None:
        """Apply LeagueCastAssist-inspired selection and hover treatments."""
        for key, button in self._toolbar.buttons.items():
            if key in COLOURS:
                selected = key == self._colour
                accent = COLOUR_ACCENTS[key]
            elif key in BRUSH_SIZES:
                selected = key == self._size_name
                accent = UI_BLUE
            elif key in ("pen", "eraser", "interact", "calibrate"):
                selected = key == self._tool
                accent = UI_BLUE
            elif key == "auto":
                selected = self._manual_box() is None
                accent = UI_BLUE
            else:
                selected = False
                accent = UI_TEXT

            background = UI_BUTTON_SELECTED if selected else UI_BUTTON
            hover = background if selected else UI_BUTTON_HOVER
            foreground = accent if (selected or key in COLOURS) else UI_TEXT
            border = accent if selected else UI_BORDER
            button.setStyleSheet(
                f"QPushButton {{ background: {background}; color: {foreground};"
                f" border: 1px solid {border}; border-radius: 5px;"
                " padding: 4px 9px; font-family: 'Segoe UI';"
                " font-size: 11px; font-weight: 700; }"
                f" QPushButton:hover {{ background: {hover}; }}"
            )


class _CaptureSurface(QWidget):
    """Nearly invisible input layer above the translucent drawing surface.

    A translucent/colour-keyed layered window is click-through on its
    transparent pixels on Windows, so mouse input needs a solid window of its
    own -- exactly like the Tk original's 2 %-opacity capture window.
    """

    def __init__(self, overlay: TelestratorOverlay) -> None:
        super().__init__(overlay)
        self._overlay = overlay
        self.setWindowFlags(WINDOW_FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setWindowOpacity(0.02)
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor("#222222"))
        self.setPalette(palette)
        self.setAutoFillBackground(True)
        _install_undo_shortcut(self, overlay.undo)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._overlay.mouse_down(event.position())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._overlay.mouse_move(event.position())
            event.accept()
            return
        self._overlay.mouse_hover(event.position())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._overlay.mouse_up()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class _TelestratorToolbar(QWidget):
    """Frameless topmost tool palette, kept separate from the canvas."""

    def __init__(self, overlay: TelestratorOverlay) -> None:
        super().__init__(overlay)
        self._overlay = overlay
        self.buttons: dict[str, QPushButton] = {}

        self.setWindowFlags(WINDOW_FLAGS)
        self.setObjectName("TelestratorToolbar")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            f"QWidget#TelestratorToolbar {{ background: {UI_BG}; }}"
            f" QFrame#TelestratorPanel {{ background: {UI_PANEL};"
            f" border: 1px solid {UI_BORDER}; }}"
            f" QLabel#TelestratorCaption {{ color: {UI_MUTED};"
            " font-family: 'Segoe UI'; font-size: 10px; font-weight: 700; }"
        )

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        panel = QFrame()
        panel.setObjectName("TelestratorPanel")
        outer.addWidget(panel)

        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(7, 5, 7, 5)
        panel_layout.setSpacing(0)

        self._controls = QWidget()
        controls_layout = QHBoxLayout(self._controls)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.setSpacing(12)
        controls_layout.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )
        panel_layout.addWidget(self._controls)

        # One line of feedback: who you are, or why the relay is refusing frames.
        self._status = QLabel("")
        self._status.setObjectName("TelestratorStatus")
        self._status.setVisible(False)
        panel_layout.addWidget(self._status)
        self._status_text = ""

        colour_row = self._make_group(controls_layout, "Colour")
        for name in COLOUR_ACCENTS:
            self._add_button(
                colour_row,
                name,
                name[0],
                lambda _checked=False, value=name: self._overlay.select_colour(value),
                COLOUR_ACCENTS[name],
            )

        brush_row = self._make_group(controls_layout, "Brush")
        for name in BRUSH_SIZES:
            self._add_button(
                brush_row,
                name,
                name,
                lambda _checked=False, value=name: self._overlay.select_size(value),
            )

        mode_row = self._make_group(controls_layout, "Mode")
        self._add_button(
            mode_row,
            "pen",
            "Draw",
            lambda: self._overlay.set_tool("pen"),
        )
        self._add_button(
            mode_row,
            "eraser",
            "Erase",
            lambda: self._overlay.set_tool("eraser"),
        )
        self._add_button(
            mode_row,
            "interact",
            "Interact",
            lambda: self._overlay.set_tool("interact"),
        )

        action_row = self._make_group(controls_layout, "Tools")
        self._add_button(action_row, "undo", "Undo", self._overlay.undo)
        self._add_button(action_row, "clear", "Clear", self._overlay.clear_all)
        self._add_button(
            action_row,
            "calibrate",
            "Calibrate",
            lambda: self._overlay.set_tool("calibrate"),
        )
        self._add_button(
            action_row,
            "auto",
            "Auto",
            self._overlay.use_auto_mapping,
        )

        comms_row = self._make_group(controls_layout, "Comms")
        self._add_button(
            comms_row,
            "messages",
            "Messages",
            self._overlay.toggle_comms,
        )

        _install_undo_shortcut(self, overlay.undo)

    def controls_width(self) -> int:
        return max(1, self._controls.sizeHint().width())

    def set_status(self, text: str, error: bool = False) -> None:
        """Show a single feedback line; an error stays until it changes."""
        if text == self._status_text:
            return

        self._status_text = text
        self._status.setText(text)
        self._status.setVisible(bool(text))
        colour = "#ff6b6b" if error else UI_MUTED
        self._status.setStyleSheet(
            f"color: {colour}; font-family: 'Segoe UI'; font-size: 11px;"
        )

    def _make_group(
        self, parent_layout: QHBoxLayout, caption: str
    ) -> QHBoxLayout:
        group = QWidget()
        group_layout = QVBoxLayout(group)
        group_layout.setContentsMargins(0, 0, 0, 0)
        group_layout.setSpacing(3)

        label = QLabel(caption.upper())
        label.setObjectName("TelestratorCaption")
        group_layout.addWidget(label)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        group_layout.addLayout(row)
        parent_layout.addWidget(group)
        return row

    def _add_button(
        self,
        row: QHBoxLayout,
        key: str,
        caption: str,
        command: Callable[[], None],
        foreground: str = UI_TEXT,
    ) -> None:
        button = QPushButton(caption)
        button.setToolTip(TOOLTIPS.get(key, ""))
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setStyleSheet(
            f"QPushButton {{ background: {UI_BUTTON}; color: {foreground};"
            f" border: 1px solid {UI_BORDER}; border-radius: 5px;"
            " padding: 4px 9px; font-family: 'Segoe UI';"
            " font-size: 11px; font-weight: 700; }"
            f" QPushButton:hover {{ background: {UI_BUTTON_HOVER}; }}"
        )
        button.clicked.connect(lambda: command())
        row.addWidget(button)
        self.buttons[key] = button


class _ControlsTrigger(QWidget):
    """Small topmost ``CONTROLS`` hover target for fullscreen mode."""

    def __init__(self, overlay: TelestratorOverlay) -> None:
        super().__init__(overlay)
        self.setWindowFlags(WINDOW_FLAGS)
        self.setObjectName("TelestratorTrigger")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(
            f"QWidget#TelestratorTrigger {{ background: {UI_PANEL};"
            f" border: 1px solid {UI_BORDER}; }}"
            f" QLabel {{ background: transparent; color: {UI_TEXT};"
            " font-family: 'Segoe UI'; font-size: 12px; font-weight: 700; }"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        label = QLabel("CONTROLS")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(label)

        _install_undo_shortcut(self, overlay.undo)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the overlay against a window found by title substring."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--title",
        default="Stream",
        help="Case-insensitive substring of the popout window title",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List visible windows and exit",
    )
    parser.add_argument(
        "--top-inset",
        type=int,
        default=0,
        help="Pixels to leave free at the top, e.g. 40 for Discord's drag bar (default: 0)",
    )
    parser.add_argument(
        "--caster",
        default="caster1",
        help="Unique commentator ID",
    )
    parser.add_argument(
        "--server",
        default="ws://127.0.0.1:8765/ws",
        help="WebSocket server address",
    )
    parser.add_argument(
        "--room",
        default="",
        help="Relay room key (optional)",
    )
    parser.add_argument(
        "--stream-aspect",
        type=float,
        default=16 / 9,
        help="Original stream aspect ratio (default: 16:9)",
    )
    args = parser.parse_args(argv)

    if args.top_inset < 0:
        parser.error("--top-inset must be non-negative")
    if args.stream_aspect <= 0:
        parser.error("--stream-aspect must be positive")

    if args.list:
        for hwnd, title in list_windows():
            print(f"{hwnd:>10}  {title}")
        return 0

    app = QApplication([sys.argv[0]])
    publisher = StrokePublisher(
        caster_id=args.caster,
        server_url=args.server,
        room=args.room,
    )
    publisher.start()

    overlay = TelestratorOverlay(
        publisher,
        args.title,
        top_inset=args.top_inset,
        stream_aspect=args.stream_aspect,
    )
    overlay.closed.connect(app.quit)
    try:
        overlay.start()
    except RuntimeError as error:
        publisher.stop()
        print(error, file=sys.stderr)
        return 1

    try:
        return app.exec()
    finally:
        publisher.stop()


if __name__ == "__main__":
    raise SystemExit(main())
