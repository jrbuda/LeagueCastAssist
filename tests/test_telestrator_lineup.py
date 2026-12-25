"""What a caster draws on a spot of the picture must reach the stream on that same spot."""

from __future__ import annotations

from ctypes import wintypes

import pytest
from PySide6.QtCore import QPointF, QRectF

from league_cast_assist.ui import telestrator_overlay as module

TITLE_BAR = 40
SPOTS = [(0.02, 0.12), (0.5, 0.5), (0.98, 0.12), (0.02, 0.98), (0.98, 0.98)]


class Publisher:
    connected = True
    assigned_name = "caster1"
    last_error = ""


class Screen:
    """The window under the drawing, as Windows would describe it."""

    def __init__(self) -> None:
        self.rect = (0.0, 0.0, 1920.0, 1080.0)
        self.fullscreen = False
        self.zoomed = False

    def IsWindow(self, _hwnd):  # noqa: N802
        return 1

    def IsIconic(self, _hwnd):  # noqa: N802
        return 0

    def IsZoomed(self, _hwnd):  # noqa: N802
        return int(self.zoomed)

    def GetForegroundWindow(self):  # noqa: N802
        return 1

    def GetWindowRect(self, _hwnd, rect):  # noqa: N802
        x, y, w, h = map(int, self.rect)
        rect._obj.left, rect._obj.top, rect._obj.right, rect._obj.bottom = x, y, x + w, y + h
        return 1

    def __getattr__(self, _name):
        return lambda *_args: 0


@pytest.fixture
def screen(monkeypatch):
    fake = Screen()
    monkeypatch.setattr(module, "user32", fake)
    monkeypatch.setattr(
        module, "screen_mapping", lambda _h: module._ScreenMapping(1.0, (0.0, 0.0), (0.0, 0.0))
    )
    monkeypatch.setattr(module, "client_area", lambda _h, _m=None: fake.rect)
    monkeypatch.setattr(
        module, "is_fullscreen_window", lambda _h, _r: fake.fullscreen or fake.zoomed
    )
    return fake


@pytest.fixture
def overlay(qapp, screen):
    made = []

    def make(inset: int = 0):
        widget = module.TelestratorOverlay(Publisher(), "x", top_inset=inset)
        widget._target = 1
        made.append(widget)
        return widget

    yield make
    for widget in made:
        widget.close()
        widget.deleteLater()
    qapp.processEvents()


def picture(rect, bar: float) -> QRectF:
    """Where a player shows a 16:9 picture under a title bar of this height."""
    x, y, w, h = rect
    height = min(h - bar, w * 9 / 16)
    width = height * 16 / 9
    return QRectF(x + (w - width) / 2, y + bar + (h - bar - height) / 2, width, height)


def spot(widget, shown: QRectF, u: float, v: float) -> QPointF:
    corner = widget.geometry().topLeft()
    return QPointF(
        shown.x() + u * shown.width() - corner.x(), shown.y() + v * shown.height() - corner.y()
    )


def draw(widget, shown: QRectF, u: float, v: float) -> None:
    widget.mouse_down(spot(widget, shown, u, v))
    widget.mouse_up()


def assert_on(widget, spots) -> None:
    strokes = widget.projected_strokes()
    assert len(strokes) == len(spots)
    for stroke, (u, v) in zip(strokes, spots, strict=True):
        assert stroke["points"][:2] == pytest.approx([u * 1920, v * 1080], abs=0.6)


@pytest.mark.parametrize(
    ("rect", "bar", "fullscreen", "zoomed"),
    [
        ((0.0, 0.0, 1920.0, 1080.0), 0, True, False),
        ((0.0, 0.0, 2560.0, 1440.0), 0, True, False),
        ((0.0, 0.0, 1920.0, 1040.0), TITLE_BAR, False, True),  # maximized: still a title bar
        ((200.0, 200.0, 1280.0, 760.0), TITLE_BAR, False, False),
        ((200.0, 0.0, 1280.0, 760.0), TITLE_BAR, False, False),  # the toolbar covers the top
        ((200.0, 200.0, 700.0, 900.0), TITLE_BAR, False, False),
        ((200.4, 200.6, 1023.5, 616.5), TITLE_BAR, False, False),  # 125% scaling
    ],
)
def test_a_mark_reaches_the_same_spot(overlay, screen, rect, bar, fullscreen, zoomed) -> None:
    screen.rect, screen.fullscreen, screen.zoomed = rect, fullscreen, zoomed
    widget = overlay(TITLE_BAR)
    widget._follow_target()
    for u, v in SPOTS:
        draw(widget, picture(rect, bar), u, v)
    assert_on(widget, SPOTS)


def test_the_drawing_stays_put_while_the_window_changes(overlay, screen) -> None:
    screen.rect = (200.0, 200.0, 1280.0, 760.0)
    widget = overlay(TITLE_BAR)
    widget._follow_target()
    for u, v in SPOTS:
        draw(widget, picture(screen.rect, TITLE_BAR), u, v)
    widget.undo()  # the last one waits to be drawn again
    draw(widget, picture(screen.rect, TITLE_BAR), *SPOTS[-1])
    widget.clear_all()
    before = [stroke["width"] for stroke in widget._undo_stack[-1][1]]

    for rect, fullscreen in (
        ((200.0, 0.0, 1280.0, 760.0), False),  # under the toolbar
        ((0.0, 0.0, 2560.0, 1440.0), True),
        ((90.0, 300.0, 700.0, 800.0), False),
        ((200.0, 200.0, 1280.0, 760.0), False),
    ):
        screen.rect, screen.fullscreen = rect, fullscreen
        widget._follow_target()
        widget.undo()  # what was cleared comes back on its spot too
        assert_on(widget, SPOTS)
        shown = picture(rect, 0 if fullscreen else TITLE_BAR)
        for stroke, (u, v) in zip(widget._strokes, SPOTS, strict=True):
            at = spot(widget, shown, u, v)
            assert stroke["points"] == pytest.approx([at.x(), at.y()], abs=0.6)
        widget.clear_all()
    assert [s["width"] for s in widget._undo_stack[-1][1]] == pytest.approx(before)


def test_a_box_set_by_hand_survives_fullscreen_and_the_toolbar(overlay, screen) -> None:
    window = (200.0, 200.0, 1280.0, 760.0)
    screen.rect = window
    widget = overlay()
    widget._follow_target()
    widget.set_tool("calibrate")
    box = widget._calibrate_rect
    widget.mouse_down(QPointF(box.right(), box.bottom()))
    widget.mouse_move(QPointF(box.right() - 300, box.bottom() - 200))
    widget.mouse_up()
    widget.set_tool("pen")
    set_by_hand = widget.current_viewport()
    assert set_by_hand[2] == pytest.approx(980)

    screen.rect, screen.fullscreen = (0.0, 0.0, 1920.0, 1080.0), True
    widget._follow_target()
    assert widget.current_viewport() == pytest.approx((0, 0, 1920, 1080))

    screen.rect, screen.fullscreen = window, False
    widget._follow_target()
    assert widget.current_viewport() == pytest.approx(set_by_hand)

    screen.rect = (200.0, 0.0, 1280.0, 760.0)  # the toolbar now covers the top
    widget._follow_target()
    x, y, w, h = set_by_hand
    assert widget.current_viewport() == pytest.approx((x, y - module.TOOLBAR_HEIGHT, w, h))

    widget.use_auto_mapping()
    assert widget.current_viewport()[2] == pytest.approx(1280)


def test_dragging_the_box_keeps_its_top_under_the_toolbar(overlay, screen) -> None:
    screen.rect = (200.0, 0.0, 1280.0, 720.0)
    widget = overlay()
    widget._follow_target()
    widget.set_tool("calibrate")
    box = widget._calibrate_rect
    assert box.top() == pytest.approx(-module.TOOLBAR_HEIGHT)
    widget.mouse_down(QPointF(600, box.bottom()))
    widget.mouse_move(QPointF(600, box.bottom() - 100))
    widget.mouse_up()
    assert widget.current_viewport() == pytest.approx((0, -module.TOOLBAR_HEIGHT, 1280, 620))


def test_a_maximized_window_is_not_fullscreen(monkeypatch) -> None:
    fake = Screen()
    monkeypatch.setattr(module, "user32", fake)
    monkeypatch.setattr(module, "is_fullscreen_window", lambda _h, _r: True)
    assert module.covers_monitor(1, wintypes.RECT())
    fake.zoomed = True
    assert not module.covers_monitor(1, wintypes.RECT())
