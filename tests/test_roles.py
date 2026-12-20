from __future__ import annotations

import pytest

from league_cast_assist.config import AppSettings
from league_cast_assist.ui.roles import RoleButtons, RoleDialog, shows_match, shows_music
from league_cast_assist.ui.telestrator_page import TelestratorPage


def test_role_defaults_to_unset_so_first_run_asks() -> None:
    assert AppSettings().ui.role is None


def test_old_settings_files_load_without_a_role() -> None:
    settings = AppSettings.model_validate({"ui": {"hover_to_describe": True}})
    assert settings.ui.role is None


@pytest.mark.parametrize(
    ("role", "match", "music"),
    [("caster", True, False), ("producer", False, True), ("both", True, True), (None, True, True)],
)
def test_tabs_per_role(role, match, music) -> None:  # noqa: ANN001
    assert shows_match(role) is match
    assert shows_music(role) is music


def test_role_buttons_round_trip(qapp) -> None:  # noqa: ANN001
    for role in ("caster", "producer", "both"):
        buttons = RoleButtons(role)
        assert buttons.role() == role
        buttons.deleteLater()


def test_role_dialog_defaults_to_both(qapp) -> None:  # noqa: ANN001
    dialog = RoleDialog(None)
    assert dialog.role() == "both"
    dialog.deleteLater()


@pytest.mark.parametrize(
    ("role", "drawing", "producing"),
    [("caster", True, False), ("producer", False, True), ("both", True, True)],
)
def test_telestrator_subtabs_follow_role(qapp, role, drawing, producing) -> None:  # noqa: ANN001
    page = TelestratorPage(AppSettings())
    try:
        page.set_role(role)
        tabs = page._roles
        assert tabs.isTabVisible(tabs.indexOf(page._drawing_tab)) is drawing
        assert tabs.isTabVisible(tabs.indexOf(page._producing_tab)) is producing
        assert tabs.isTabVisible(tabs.currentIndex())
    finally:
        page.shutdown()
        page.deleteLater()
        qapp.processEvents()


def test_switching_caster_to_producer_lands_on_producing(qapp) -> None:  # noqa: ANN001
    page = TelestratorPage(AppSettings())
    try:
        page.set_role("caster")
        page._roles.setCurrentWidget(page._drawing_tab)
        page.set_role("producer")
        assert page._roles.currentWidget() is page._producing_tab
    finally:
        page.shutdown()
        page.deleteLater()
        qapp.processEvents()
