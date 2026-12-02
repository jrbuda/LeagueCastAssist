from __future__ import annotations

import pytest

from league_cast_assist.config import AppSettings
from league_cast_assist.ui.telestrator_page import HOSTED_RELAY_URL, TelestratorPage


@pytest.fixture
def make_page(qapp):  # noqa: ANN001, ANN201
    """Build pages and tear them down deterministically.

    Top-level Qt widgets that outlive ``QApplication`` are a segmentation fault
    waiting to happen at interpreter exit, so every page built here is shut
    down, deleted and flushed while the app is definitely still alive.
    """
    pages: list[TelestratorPage] = []

    def build(settings: AppSettings) -> TelestratorPage:
        page = TelestratorPage(settings)
        pages.append(page)
        return page

    yield build

    for page in pages:
        page.shutdown()
        page.deleteLater()
    qapp.processEvents()


def test_page_builds_and_builds_links(make_page) -> None:  # noqa: ANN001
    settings = AppSettings()
    settings.telestrator.room_code = "friday-night"

    page = make_page(settings)

    assert page._overlay_url.text() == (
        "https://lca.budaslounge.com/telestrator/overlay?room=friday-night"
    )
    assert page._control_url.text().endswith("/control?room=friday-night")


def test_codes_are_normalised_when_edited(make_page) -> None:  # noqa: ANN001
    settings = AppSettings()
    page = make_page(settings)

    page._room_edit.setText("FRIDAY-NIGHT")
    page._on_room_changed()

    assert page._room_edit.text() == "friday-night"
    assert settings.telestrator.room_code == "friday-night"
    assert "room=friday-night" in page._overlay_url.text()


def test_an_invalid_code_is_not_quietly_rewritten(make_page) -> None:  # noqa: ANN001
    settings = AppSettings()
    page = make_page(settings)

    page._room_edit.setText("friday night")
    page._on_room_changed()

    assert settings.telestrator.room_code == ""
    assert page._overlay_url.text() == ""


def test_password_is_carried_into_both_links(make_page) -> None:  # noqa: ANN001
    settings = AppSettings()
    settings.telestrator.room_code = "cast-one"
    settings.telestrator.room_password = "hunter 2"

    page = make_page(settings)

    assert "password=hunter%202" in page._overlay_url.text()
    assert "password=hunter%202" in page._control_url.text()


def test_links_follow_a_locally_hosted_relay(make_page) -> None:  # noqa: ANN001
    settings = AppSettings()
    settings.telestrator.room_code = "cast-one"
    settings.telestrator.relay_url = ""
    settings.telestrator.port = 9123

    page = make_page(settings)

    assert page._overlay_url.text() == "http://127.0.0.1:9123/overlay?room=cast-one"
    assert page._host_check.isChecked() is True


def test_no_code_means_no_links_until_one_is_picked(make_page) -> None:  # noqa: ANN001
    settings = AppSettings()
    settings.telestrator.room_code = ""

    page = make_page(settings)

    assert page._host_check.isChecked() is False
    assert page._overlay_url.text() == ""
    assert settings.telestrator.relay_url == HOSTED_RELAY_URL
    # A code can be generated in either mode now: rooms are per code.
    assert page._new_code_button.isEnabled() is True


def test_new_code_is_usable_and_memorable(make_page) -> None:  # noqa: ANN001
    settings = AppSettings()
    page = make_page(settings)

    page._new_room_code()
    code = settings.telestrator.room_code

    assert code
    assert 3 <= len(code) <= 32
    assert page._room_edit.text() == code


def test_blank_display_name_is_left_to_the_relay(make_page) -> None:  # noqa: ANN001
    settings = AppSettings()
    page = make_page(settings)

    assert page._caster_edit.text() == ""
    assert settings.telestrator.caster_id == ""
