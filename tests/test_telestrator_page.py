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


def test_links_always_point_at_the_hosted_relay(make_page) -> None:  # noqa: ANN001
    settings = AppSettings()
    settings.telestrator.room_code = "cast-one"
    # Even a stale setting that asks for a local relay must not produce
    # loopback links: the app has no hosting mode any more.
    settings.telestrator.relay_url = ""

    page = make_page(settings)

    assert page._overlay_url.text() == (
        "https://lca.budaslounge.com/telestrator/overlay?room=cast-one"
    )
    assert page._ws_url() == HOSTED_RELAY_URL
    assert not hasattr(page, "_host_check")


def test_no_code_means_no_links_until_one_is_picked(make_page) -> None:  # noqa: ANN001
    settings = AppSettings()
    settings.telestrator.room_code = ""

    page = make_page(settings)

    assert page._overlay_url.text() == ""
    assert settings.telestrator.relay_url == HOSTED_RELAY_URL
    assert page._new_code_button.isEnabled() is True


def test_display_name_is_on_the_drawing_tab_not_hidden(make_page) -> None:  # noqa: ANN001
    settings = AppSettings()
    page = make_page(settings)

    caster_tab = page._roles.widget(0)
    assert page._caster_edit.parent() is caster_tab
    assert page._caster_edit.isVisibleTo(caster_tab)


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


class _FakeLink:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []

    def send(self, action: str, **properties) -> None:  # noqa: ANN003
        self.sent.append((action, properties))

    def stop(self) -> None:
        pass


class _FakePublisher:
    assigned_name = "caster2"

    def stop(self) -> None:
        pass


def test_stopping_drawing_removes_your_own_layer(make_page) -> None:  # noqa: ANN001
    settings = AppSettings()
    page = make_page(settings)
    link = _FakeLink()
    page._link = link  # type: ignore[assignment]
    page._publisher = _FakePublisher()  # type: ignore[assignment]

    page._stop_drawing()

    assert ("remove", {"caster": "caster2"}) in link.sent
    assert page._publisher is None
