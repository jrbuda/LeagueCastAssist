from __future__ import annotations

from PySide6.QtCore import QRectF

from league_cast_assist.ui.telestrator_overlay import (
    CALIBRATE_MIN_H,
    CALIBRATE_MIN_W,
    calibration_target,
    dragged_rect,
    snapped_rect,
)

BOX = QRectF(100, 50, 800, 450)


def test_corners_win_over_edges() -> None:
    assert calibration_target(100, 50, BOX) == "nw"
    assert calibration_target(900, 500, BOX) == "se"
    assert calibration_target(900, 50, BOX) == "ne"
    assert calibration_target(100, 500, BOX) == "sw"


def test_edges_and_body() -> None:
    assert calibration_target(500, 50, BOX) == "n"
    assert calibration_target(500, 500, BOX) == "s"
    assert calibration_target(100, 275, BOX) == "w"
    assert calibration_target(900, 275, BOX) == "e"
    assert calibration_target(500, 275, BOX) == "move"


def test_outside_the_box_is_ignored() -> None:
    assert calibration_target(20, 20, BOX) is None
    assert calibration_target(1000, 275, BOX) is None


def test_dragging_a_corner_resizes() -> None:
    moved = dragged_rect(BOX, "se", 50, 30, 1920, 1080)

    assert moved.left() == BOX.left()
    assert moved.top() == BOX.top()
    assert moved.width() == BOX.width() + 50
    assert moved.height() == BOX.height() + 30


def test_dragging_inside_moves_without_changing_size() -> None:
    moved = dragged_rect(BOX, "move", -40, 25, 1920, 1080)

    assert (moved.width(), moved.height()) == (BOX.width(), BOX.height())
    assert (moved.left(), moved.top()) == (BOX.left() - 40, BOX.top() + 25)


def test_move_is_clamped_to_the_canvas() -> None:
    moved = dragged_rect(BOX, "move", -5000, -5000, 1920, 1080)

    assert moved.left() == 0
    assert moved.top() == 0
    assert moved.width() == BOX.width()


def test_resize_respects_a_minimum_size() -> None:
    squeezed = dragged_rect(BOX, "se", -5000, -5000, 1920, 1080)

    assert squeezed.width() >= CALIBRATE_MIN_W
    assert squeezed.height() >= CALIBRATE_MIN_H


def test_snapping_pulls_edges_to_the_border() -> None:
    almost = QRectF(6, 5, 1909, 1070)

    snapped = snapped_rect(almost, 1920, 1080)

    assert (snapped.left(), snapped.top()) == (0, 0)
    assert (snapped.right(), snapped.bottom()) == (1920, 1080)


def test_snapping_leaves_a_centred_box_alone() -> None:
    snapped = snapped_rect(BOX, 1920, 1080)

    assert snapped == BOX
