from __future__ import annotations

from league_cast_assist.config import AppSettings
from league_cast_assist.data.controller import AppController


def _controller() -> tuple[AppController, list]:
    states: list = []
    return AppController(AppSettings(), states.append, lambda _status: None), states


def test_loading_status_carries_the_progress_fraction() -> None:
    controller, states = _controller()

    controller._set_loading(True, "Downloading icons", 240, 906)

    state = states[-1]
    assert state.loading_active is True
    assert state.loading_message == "Downloading icons"
    assert "240/906" in state.status


def test_loading_status_without_a_total_is_just_the_message() -> None:
    controller, states = _controller()

    controller._set_loading(True, "Checking champion and item data", 0, 0)

    assert states[-1].status == "Checking champion and item data"


def test_progress_lines_keep_the_patch_context() -> None:
    controller, states = _controller()
    controller._loading_context = "New patch"

    controller._set_loading_progress("Downloading icons", 5, 10)

    assert states[-1].loading_message == "New patch — Downloading icons"


def test_clearing_loading_leaves_no_stale_status() -> None:
    controller, states = _controller()

    controller._set_loading(True, "Downloading icons", 1, 2)
    controller._set_loading(False, "Static data ready", 2, 2)

    assert states[-1].loading_active is False
    assert states[-1].status == "Static data ready"
