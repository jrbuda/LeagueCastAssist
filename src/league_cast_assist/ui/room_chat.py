"""The conversation of the room: one for this LCA, however many windows show it.

The Telestrator page owns it and hands it what the room link receives. The Messages tab,
the message window, the popup and the drawing toolbar only show it.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Protocol

from PySide6.QtCore import QObject, Signal

MAX_MESSAGES = 250


class Link(Protocol):
    connected: bool
    assigned_name: str

    def send_chat(self, text: str, to: str = "") -> bool: ...

    def send_receipt(self, ids: list[str], seen: bool) -> bool: ...


def _ids(messages: Iterable[dict[str, Any]]) -> list[str]:
    return [message["id"] for message in messages if isinstance(message.get("id"), str)]


class RoomChat(QObject):
    added = Signal(dict)
    arrived = Signal(dict)  # just now, and from somebody else
    cleared = Signal()
    changed = Signal()  # connection, own name, or who is in the room
    receipt_changed = Signal(object)  # message id
    unread_changed = Signal(int)
    failed = Signal(str, str)  # what went wrong, the text that was not sent

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._link: Link | None = None
        self.connected = False
        self.name = ""
        self.peers: list[dict[str, str]] = []
        self.messages: list[dict[str, Any]] = []
        self.receipts: dict[str, dict[str, list[str]]] = {}
        self._known: set[Any] = set()
        self._unread: set[Any] = set()
        self._seen: set[Any] = set()
        self._sending = ""

    # ── connection ─────────────────────────────────────────────────────────
    def set_link(self, link: Link | None) -> None:
        self._link = link
        self.sync()

    def sync(self) -> None:
        """Take over the state of the link, which lives in its own thread."""
        connected = self._link is not None and self._link.connected
        name = (self._link.assigned_name if self._link is not None else "") or self.name
        if (connected, name) != (self.connected, self.name):
            self.connected, self.name = connected, name
            self.changed.emit()

    def forget(self) -> None:
        """Another room: nothing of the last one stays."""
        self.messages.clear()
        self.receipts.clear()
        self.peers = []
        self.name = ""
        self._sending = ""
        for ids in (self._known, self._unread, self._seen):
            ids.clear()
        self.cleared.emit()
        self.changed.emit()
        self.unread_changed.emit(0)

    # ── from the room ──────────────────────────────────────────────────────
    def handle(self, event: dict[str, Any]) -> None:
        self.sync()
        kind = event.get("type")
        if kind == "chat":
            if self.add(event) and not self.is_own(event):
                self._unread.add(event.get("id"))
                self.unread_changed.emit(self.unread)
                self._tell([event], seen=False)
                self.arrived.emit(event)
        elif kind == "chat_history":
            messages = event.get("messages")
            if not isinstance(messages, list):
                return
            for message in messages:
                self.add(message)
            others = [m for m in self.messages if not self.is_own(m)]
            self._tell(others, seen=False)
            # What was looked at while the connection was away.
            self._tell([m for m in others if m.get("id") in self._seen], seen=True)
        elif kind == "presence":
            peers = event.get("peers")
            if isinstance(peers, list):
                self.peers = [
                    peer
                    for peer in peers
                    if isinstance(peer, dict) and isinstance(peer.get("name"), str)
                ]
                self.changed.emit()
        elif kind == "receipts":
            items = event.get("items")
            for message_id, item in (items if isinstance(items, dict) else {}).items():
                if isinstance(item, dict):
                    self.receipts[message_id] = {
                        key: [name for name in item.get(key) or [] if isinstance(name, str)]
                        for key in ("people", "delivered", "seen")
                    }
                    self.receipt_changed.emit(message_id)
        elif kind == "error":
            text, self._sending = self._sending, ""
            self.failed.emit(str(event.get("detail") or "The message was not sent"), text)

    def add(self, message: Any) -> bool:
        """Take in one message; ``False`` when it is known already or not a message."""
        if not isinstance(message, dict):
            return False
        if not isinstance(message.get("text"), str) or not isinstance(message.get("sender"), str):
            return False
        message_id = message.get("id")
        if message_id is not None:
            if message_id in self._known:
                return False
            self._known.add(message_id)
        self.messages.append(message)
        del self.messages[:-MAX_MESSAGES]
        if self.is_own(message):
            self._sending = ""
        self.added.emit(message)
        return True

    # ── to the room ────────────────────────────────────────────────────────
    def send(self, text: str, to: str = "") -> bool:
        if self._link is None or not self._link.send_chat(text, to):
            self.failed.emit("Not connected. Join the room first.", text)
            return False
        self._sending = text
        return True

    def mark_seen(self, messages: Iterable[dict[str, Any]] | None = None) -> None:
        """Somebody looked at these messages, or at the whole conversation."""
        new = [
            message
            for message in (self.messages if messages is None else messages)
            if not self.is_own(message) and message.get("id") not in self._seen
        ]
        if not new:
            return
        ids = {message.get("id") for message in new}
        self._seen |= ids
        self._tell(new, seen=True)
        if self._unread & ids:
            self._unread -= ids
            self.unread_changed.emit(self.unread)

    def _tell(self, messages: list[dict[str, Any]], *, seen: bool) -> None:
        ids = _ids(messages)[-100:]
        if ids and self._link is not None:
            self._link.send_receipt(ids, seen)

    # ── for the windows ────────────────────────────────────────────────────
    @property
    def unread(self) -> int:
        return len(self._unread)

    def is_own(self, message: dict[str, Any]) -> bool:
        return bool(self.name) and message.get("sender") == self.name

    def receipt_text(self, message: dict[str, Any]) -> str:
        """Under an own message: how far it got. Empty when the room cannot tell."""
        receipt = self.receipts.get(str(message.get("id")))
        if receipt is None or not self.is_own(message):
            return ""
        people, seen = receipt["people"], receipt["seen"]
        if seen:
            if message.get("to"):
                return "Seen"
            if len(people) > 1 and set(people) <= set(seen):
                return "Seen by everyone"
            return "Seen by " + ", ".join(seen)
        if receipt["delivered"]:
            if message.get("to") or set(people) <= set(receipt["delivered"]):
                return "Delivered"
            return "Delivered to " + ", ".join(receipt["delivered"])
        return ""
