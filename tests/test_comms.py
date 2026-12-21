from __future__ import annotations

import pytest
from PySide6.QtCore import QRect, QSize

from league_cast_assist.config import AppSettings
from league_cast_assist.models import MatchState
from league_cast_assist.ui.comms import (
    CommsPanel,
    MessagePopup,
    popup_rect,
)
from league_cast_assist.ui.settings_dialog import SettingsDialog
from league_cast_assist.ui.telestrator_page import TelestratorPage


@pytest.fixture
def make_page(qapp):  # noqa: ANN001, ANN201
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


def test_popup_rect_stays_inside_each_corner() -> None:
    target = QRect(100, 100, 1600, 900)
    size = QSize(360, 240)

    top_right = popup_rect(target, size, "top-right", 16)
    assert top_right.right() == target.right() - 16
    assert top_right.top() == target.top() + 16

    bottom_left = popup_rect(target, size, "bottom-left", 16)
    assert bottom_left.left() == target.left() + 16
    assert bottom_left.bottom() == target.bottom() - 16

    tiny = popup_rect(QRect(0, 0, 200, 100), size, "top-right", 16)
    assert tiny.width() <= 200 - 32
    assert tiny.height() <= 100 - 32


def test_comms_panel_deduplicates_and_lists_recipients(qapp) -> None:  # noqa: ANN001
    panel = CommsPanel()
    panel.set_connected(True, "producer")
    panel.set_peers(
        [
            {"name": "producer", "role": "producer"},
            {"name": "alice", "role": "caster"},
            {"name": "bob", "role": "caster"},
        ]
    )

    message = {
        "type": "chat",
        "id": 1,
        "sender": "alice",
        "role": "caster",
        "text": "can you hear me?",
        "to": "",
        "at": 1_700_000_000,
    }
    assert panel.add_message(message) is True
    assert panel.add_message(message) is False
    assert panel.message_count == 1

    recipients = [panel._target.itemData(index) for index in range(panel._target.count())]
    assert recipients == ["", "alice", "bob"]

    panel.deleteLater()
    qapp.processEvents()


def test_comms_panel_sends_enter_to_selected_recipient(qapp) -> None:  # noqa: ANN001
    panel = CommsPanel()
    panel.set_connected(True, "producer")
    panel.set_peers([{"name": "alice", "role": "caster"}])
    panel._target.setCurrentIndex(1)
    sent: list[tuple[str, str]] = []
    panel.send_requested.connect(lambda text, target: sent.append((text, target)))

    panel._input.setText("check the lower third")
    panel._input.returnPressed.emit()

    assert sent == [("check the lower third", "alice")]
    assert panel._input.text() == ""

    panel.deleteLater()
    qapp.processEvents()


def test_popup_pushes_messages_without_raising(qapp) -> None:  # noqa: ANN001
    popup = MessagePopup()
    target = QRect(0, 0, 1920, 1080)
    for index in range(4):
        popup.push(
            {
                "type": "chat",
                "id": index,
                "sender": "producer",
                "role": "producer",
                "text": "message " * 20,
                "to": "",
                "at": 1_700_000_000,
            },
            target=target,
            corner="top-right",
            seconds=4,
            capture_hidden=False,
        )
    assert len(popup._messages) == 3
    assert popup.isVisible()
    popup.hide()
    popup.deleteLater()
    qapp.processEvents()


def test_page_message_tab_and_live_switch(make_page, monkeypatch) -> None:  # noqa: ANN001
    settings = AppSettings()
    monkeypatch.setattr(
        "league_cast_assist.ui.telestrator_page.save_settings", lambda _settings: None
    )
    page = make_page(settings)
    page._apply_presence(
        {
            "type": "presence",
            "peers": [
                {"name": "alice", "role": "caster"},
                {"name": "producer", "role": "producer"},
            ],
        }
    )
    page._incoming_message(
        {
            "type": "chat",
            "id": 1,
            "sender": "alice",
            "role": "caster",
            "text": "ready when you are",
            "to": "",
            "at": 1_700_000_000,
        }
    )

    assert page._comms_panel.message_count == 1
    assert page._roles.tabText(page._roles.indexOf(page._messages_tab)) == "Messages (1)"

    page._roles.setCurrentWidget(page._messages_tab)
    assert page._roles.tabText(page._roles.indexOf(page._messages_tab)) == "Messages"

    index = page._display_combo.findData("window")
    page._display_combo.setCurrentIndex(index)
    page._on_display_mode_changed()
    assert settings.telestrator.message_display == "window"


def test_page_message_display_from_settings(qapp) -> None:  # noqa: ANN001
    settings = AppSettings()
    settings.telestrator.message_display = "panel"
    page = TelestratorPage(settings)
    try:
        assert page._display_combo.currentData() == "panel"
    finally:
        page.shutdown()
        page.deleteLater()
        qapp.processEvents()


def test_settings_dialog_collects_message_preferences(qapp) -> None:  # noqa: ANN001
    settings = AppSettings()
    dialog = SettingsDialog(settings, MatchState())
    try:
        dialog._producer_name.setText("desk-two")
        dialog._message_display.setCurrentIndex(
            dialog._message_display.findData("both")
        )
        dialog._message_corner.setCurrentIndex(
            dialog._message_corner.findData("bottom-left")
        )
        dialog._message_seconds.setValue(12)
        dialog._message_capture.setChecked(False)
        dialog._accept_settings_without_closing()

        assert dialog.settings.telestrator.producer_name == "desk-two"
        assert dialog.settings.telestrator.message_display == "both"
        assert dialog.settings.telestrator.message_popup_corner == "bottom-left"
        assert dialog.settings.telestrator.message_popup_seconds == 12
        assert dialog.settings.telestrator.message_hide_from_capture is False
    finally:
        dialog.deleteLater()
        qapp.processEvents()


if __name__ == "__main__":
    raise SystemExit()
