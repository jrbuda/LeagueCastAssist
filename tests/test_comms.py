from __future__ import annotations

import pytest
from PySide6.QtCore import QPointF, QRect, QSize, Qt
from PySide6.QtGui import QEnterEvent

from league_cast_assist.config import AppSettings
from league_cast_assist.models import MatchState
from league_cast_assist.ui.comms import (
    CommsPanel,
    CommsWindow,
    MessagePopup,
    popup_rect,
)
from league_cast_assist.ui.room_chat import RoomChat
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


class Link:
    """What the page's connection to the room looks like from the conversation."""

    def __init__(self, name: str = "ann", connected: bool = True) -> None:
        self.assigned_name, self.connected = name, connected
        self.sent: list[tuple[str, str]] = []
        self.receipts: list[tuple[list[str], bool]] = []

    def send_chat(self, text: str, to: str = "") -> bool:
        if self.connected:
            self.sent.append((text, to))
        return self.connected

    def send_receipt(self, ids: list[str], seen: bool) -> bool:
        self.receipts.append((ids, seen))
        return self.connected


@pytest.fixture
def chat(qapp):  # noqa: ANN001, ANN201
    chat = RoomChat()
    chat.set_link(Link())
    yield chat
    chat.deleteLater()
    qapp.processEvents()


@pytest.fixture
def panel(chat, qapp):  # noqa: ANN001, ANN201
    panel = CommsPanel(chat)
    yield panel
    panel.deleteLater()
    qapp.processEvents()


def said(message_id: str, sender: str, text: str = "hello", to: str = "") -> dict:
    return {"type": "chat", "id": message_id, "sender": sender, "text": text, "to": to, "at": 1}


def receipts(message_id: str, people: list[str], delivered: list[str], seen: list[str]) -> dict:
    item = {"people": people, "delivered": delivered, "seen": seen}
    return {"type": "receipts", "items": {message_id: item}}


def recipients(panel: CommsPanel) -> list[str]:
    return [panel._target.itemData(index) for index in range(panel._target.count())]


def test_a_message_shows_once_and_you_are_not_in_your_own_list(chat, panel) -> None:
    chat.handle({"type": "presence", "peers": [{"name": "ann"}, {"name": "bob"}, {"name": 7}]})
    chat.handle(said("1", "bob"))
    chat.handle({"type": "chat_history", "messages": [said("1", "bob"), said("0", "bob")]})
    assert panel.message_count == 2
    assert recipients(panel) == ["", "bob"]


def test_enter_sends_to_the_chosen_person(chat, panel) -> None:
    chat.handle({"type": "presence", "peers": [{"name": "bob", "role": "caster"}]})
    panel._target.setCurrentIndex(1)
    panel._input.setText("check the lower third")
    panel._input.returnPressed.emit()
    assert chat._link.sent == [("check the lower third", "bob")]
    assert panel._input.text() == ""


def test_a_private_message_never_goes_to_everyone_instead(chat, panel) -> None:
    chat.handle({"type": "presence", "peers": [{"name": "bob", "role": "caster"}]})
    panel._target.setCurrentIndex(1)
    chat.handle({"type": "presence", "peers": []})
    assert panel._target.currentData() == "bob"
    assert "left" in panel._target.currentText()


def test_text_that_was_not_sent_comes_back(chat, panel) -> None:
    panel._input.setText("two minutes")
    chat._link.connected = False
    panel._submit()
    assert panel._input.text() == "two minutes"

    chat._link.connected = True
    panel._submit()
    assert panel._input.text() == ""
    chat.handle({"type": "error", "about": "chat", "detail": "bob is not in the room"})
    assert panel._input.text() == "two minutes"
    assert "bob is not" in panel._identity.text()


def test_seen_needs_somebody_who_looks(chat) -> None:
    link = chat._link
    arrived, unread = [], []
    chat.arrived.connect(arrived.append)
    chat.unread_changed.connect(unread.append)
    chat.handle(said("1", "bob"))
    chat.handle(said("2", "ann"))  # my own
    assert link.receipts == [(["1"], False)]
    assert [message["id"] for message in arrived] == ["1"]

    chat.mark_seen()
    chat.mark_seen()
    assert link.receipts == [(["1"], False), (["1"], True)]
    assert unread == [1, 0]


def test_what_was_seen_without_a_connection_is_told_later(chat) -> None:
    chat.handle(said("1", "bob"))
    chat._link.connected = False
    chat.mark_seen()
    chat._link.connected = True
    chat._link.receipts.clear()
    chat.handle({"type": "chat_history", "messages": [said("1", "bob")]})
    assert chat._link.receipts == [(["1"], False), (["1"], True)]


def test_the_popup_only_counts_when_the_pointer_is_on_it(qapp) -> None:  # noqa: ANN001
    popup, looked = MessagePopup(), []
    popup.looked_at.connect(looked.append)
    target = QRect(0, 0, 1920, 1080)
    popup.push(said("1", "bob"), target=target, capture_hidden=False)
    assert looked == []
    popup.enterEvent(QEnterEvent(QPointF(), QPointF(), QPointF()))
    popup.push(said("2", "bob"), target=target, capture_hidden=False)
    assert [[message["id"] for message in group] for group in looked] == [["1"], ["1", "2"]]
    popup.hide()
    popup.push(said("3", "bob"), target=target, capture_hidden=False)
    assert len(looked) == 2
    popup.close()
    popup.deleteLater()
    qapp.processEvents()


def test_how_far_a_message_got(chat, panel) -> None:
    chat.handle(said("1", "ann"))
    chat.handle(said("2", "ann", to="bob"))
    message, private = chat.messages
    label = panel._cards[0][1]
    assert chat.receipt_text(message) == "" and label.isHidden()

    people = ["bob", "cat"]
    for delivered, seen, text in (
        (["bob"], [], "Delivered to bob"),
        (people, [], "Delivered"),
        (people, ["cat"], "Seen by cat"),
        (people, people, "Seen by everyone"),
    ):
        chat.handle(receipts("1", people, delivered, seen))
        assert label.text() == text and not label.isHidden()
    chat.handle(receipts("2", ["bob"], ["bob"], ["bob"]))
    assert chat.receipt_text(private) == "Seen"


def test_the_message_window_is_on_top_from_the_start(chat, qapp) -> None:  # noqa: ANN001
    window = CommsWindow(chat)
    assert window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
    window.force_close()
    window.deleteLater()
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
    page._chat.handle(
        {
            "type": "presence",
            "peers": [
                {"name": "alice", "role": "caster"},
                {"name": "producer", "role": "producer"},
            ],
        }
    )
    page._chat.handle(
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

    page._chat.mark_seen()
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
