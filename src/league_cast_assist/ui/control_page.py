"""The Control tab: claim a channel and its resources (contract §6), for producers."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.config import AppSettings
from league_cast_assist.hub.claims import ENDED, RENEW_FAILING, ClaimSession
from league_cast_assist.hub.errors import HubError
from league_cast_assist.hub.resources import ResourceWatcher
from league_cast_assist.overlay.publisher import LiveGame, OverlayPublisher
from league_cast_assist.ui.admin_page import AdminPage, is_admin
from league_cast_assist.ui.autostream_page import AutoStreamPage
from league_cast_assist.ui.hub_session import HubCall, HubSession
from league_cast_assist.ui.nodes_page import NodesPage
from league_cast_assist.ui.overlay_page import OverlayPage
from league_cast_assist.ui.power import StillHereDialog, claim_status
from league_cast_assist.ui.threeview_page import ThreeViewPage
from league_cast_assist.ui.voicebots_page import VoiceBotsPage

LOGGER = logging.getLogger(__name__)

YELLOW = "background:#5c4b00;color:#fff3c4;padding:6px;border-radius:4px;"
RED = "background:#5c1a1a;color:#ffd6d6;padding:6px;border-radius:4px;"
IDLE_RELEASED = (
    "The nodes were released because nobody answered whether they are still needed. "
    "Claim them again to go on."
)


def resource_label(resource: str) -> str:
    kind, _, name = resource.partition(":")
    return {
        "voicebots": "VoiceBots",
        "overlay": "Overlay",
        "autostream": "AutoStream",
        "threeview": "Three-lane view",
    }.get(kind, name)


def rival(resource: str) -> str | None:
    """AutoStream and the three-lane view never run together (contract §5.2)."""
    kind = resource.split(":", 1)[0]
    return {"autostream": "threeview", "threeview": "autostream"}.get(kind)


def conflict_text(error: HubError) -> str:
    conflicts = error.extra.get("conflicts")
    if error.code != "claimed_by_other" or not isinstance(conflicts, list):
        return error.detail
    return "\n".join(
        f"{resource_label(str(c.get('resource', '')))} is held by {c.get('name')} "
        f"on {c.get('channel')}"
        for c in conflicts
    )


class ControlPage(QWidget):
    """Sub-tabs added by later pages go into ``tabs``; they use ``claim_session``."""

    _claim_changed = Signal()
    _doc_arrived = Signal(object)
    _published = Signal()

    def __init__(
        self,
        hub: HubSession,
        parent: QWidget | None = None,
        live_game: Callable[[], bool] = lambda: False,
        settings: Callable[[], AppSettings] | None = None,
        save_settings: Callable[[], object] = lambda: None,
    ) -> None:
        super().__init__(parent)
        self._hub = hub
        self._active = False
        self._doc: dict[str, Any] | None = None
        self._channels: list[str] = []
        self._ticked: set[str] = set()
        self._held: set[str] = set()  # what the ticks were last set from
        self._boxes: dict[str, QCheckBox] = {}
        self._call: HubCall | None = None
        self._message = ""
        self._pending_channels: list[str] = []

        self.claim_session = ClaimSession(hub.client, on_change=self._claim_changed.emit)
        self._watcher = ResourceWatcher(hub.client, on_doc=self._doc_arrived.emit)
        self._claim_changed.connect(self._on_claim_changed)
        self._doc_arrived.connect(self._on_doc)
        hub.before_sign_out = lambda: self.claim_session.release(timeout=3)
        hub.changed.connect(self._on_hub_changed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._test_bar = QLabel()
        self._test_bar.setStyleSheet(YELLOW + "font-weight:bold;")
        self._test_bar.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self._test_bar)
        self._power = QLabel()  # above the sub-tabs: it matters on each of them
        self._power.setTextFormat(Qt.TextFormat.PlainText)
        self._power.setWordWrap(True)
        layout.addWidget(self._power)
        self._hub_ahead = 0.0  # the hub's clock minus this computer's
        self.still_here = StillHereDialog(self)
        self.still_here.now = lambda: time.time() + self._hub_ahead
        self.still_here.answered.connect(self._still_here_answered)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_claim_tab(), "Claim")
        self.voicebots_page = VoiceBotsPage(hub, self.claim_session, live_game)
        self.tabs.addTab(self.voicebots_page, "VoiceBots")
        self.live_game_data = LiveGame()
        self._publisher = OverlayPublisher(
            self.claim_session, self.live_game_data, on_change=self._published.emit
        )
        self.overlay_page = OverlayPage(self._publisher)
        self._published.connect(self.overlay_page.render_all)
        self.tabs.addTab(self.overlay_page, "Overlay")
        self.autostream_page = AutoStreamPage(hub, self.claim_session)
        self.tabs.addTab(self.autostream_page, "AutoStream")
        self.threeview_page = ThreeViewPage(
            hub, self.claim_session, settings=settings, save=save_settings
        )
        self.tabs.addTab(self.threeview_page, "Three-lane view")
        self.nodes_page = NodesPage(hub, self.claim_session)
        self.tabs.addTab(self.nodes_page, "Nodes")
        self.admin_page = AdminPage(hub)
        self.tabs.addTab(self.admin_page, "Admin")
        self.tabs.currentChanged.connect(self._on_sub_tab)
        layout.addWidget(self.tabs, 1)
        self._on_hub_changed()

    # ── layout ─────────────────────────────────────────────────────────────
    def _build_claim_tab(self) -> QWidget:
        self._stack = QStackedWidget()

        signed_out = QWidget()
        out_layout = QVBoxLayout(signed_out)
        out_layout.addStretch(1)
        self._sign_in = QPushButton("Sign in with Discord")
        self._sign_in.clicked.connect(self._sign_in_clicked)
        out_layout.addWidget(self._sign_in, 0, Qt.AlignmentFlag.AlignCenter)
        out_layout.addStretch(2)
        self._stack.addWidget(signed_out)

        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)
        self._banner = QLabel()
        self._banner.setTextFormat(Qt.TextFormat.PlainText)
        self._banner.setWordWrap(True)
        layout.addWidget(self._banner)

        form = QFormLayout()
        self._channel = QComboBox()
        self._channel.currentIndexChanged.connect(lambda _i: self._render_resources())
        form.addRow("Twitch channel", self._channel)
        layout.addLayout(form)

        box = QGroupBox("Resources")
        self._box_layout = QVBoxLayout(box)
        layout.addWidget(box)
        self._stale = QLabel("Node list may be out of date")
        self._stale.setObjectName("Muted")
        layout.addWidget(self._stale)

        buttons = QHBoxLayout()
        self._claim = QPushButton("CLAIM")
        self._claim.clicked.connect(self._claim_clicked)
        self._update = QPushButton("Update")
        self._update.clicked.connect(self._update_clicked)
        self._release = QPushButton("RELEASE")
        self._release.clicked.connect(self._release_clicked)
        for button in (self._claim, self._update, self._release):
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        self._note = QLabel()
        self._note.setTextFormat(Qt.TextFormat.PlainText)
        self._note.setWordWrap(True)
        layout.addWidget(self._note)
        layout.addStretch(1)
        self._stack.addWidget(page)
        return self._stack

    # ── outside events ─────────────────────────────────────────────────────
    @property
    def worker(self) -> HubCall | None:
        """The claim call in progress, if any; the window waits for it at close."""
        return self._call

    def set_active(self, active: bool) -> None:
        """Shown for producers only; nothing runs in the background for anyone else."""
        self._active = active
        self._on_hub_changed()

    def shutdown(self) -> None:
        """App exit: give the claim up, waiting at most 3 s (contract §6.6)."""
        self.still_here.ask(None)
        self._watcher.stop()
        self._publisher.close()
        self.claim_session.release_within(3)
        self.claim_session.close()

    def _on_hub_changed(self) -> None:
        client = self._hub.client
        signed_in = client.signed_in
        self._stack.setCurrentIndex(1 if signed_in else 0)
        self._sign_in.setText("Cancel" if self._hub.signing_in else "Sign in with Discord")
        self._sign_in.setEnabled(self._hub.signing_in or not self._hub.busy)

        user, servers = client.user, client.servers
        test = user is not None and servers and user.server != servers[0].id
        if test:
            name = next((s.name for s in servers if s.id == user.server), user.server)
            self._test_bar.setText(f"TEST SERVER: {name}")
        self._test_bar.setVisible(bool(test))

        self.voicebots_page.on_hub_changed()
        self.autostream_page.on_hub_changed()
        self.threeview_page.on_hub_changed()
        self.threeview_page.serve(self._active and signed_in)
        self.nodes_page.on_hub_changed()
        admin = signed_in and is_admin(self._hub)
        for page, visible in (
            (self.voicebots_page, signed_in),
            (self.overlay_page, signed_in),
            (self.autostream_page, signed_in),
            (self.threeview_page, signed_in),
            (self.nodes_page, signed_in),
            (self.admin_page, admin),
        ):
            index = self.tabs.indexOf(page)
            if not visible and self.tabs.currentIndex() == index:
                self.tabs.setCurrentIndex(0)
            self.tabs.setTabVisible(index, visible)

        if self._active and signed_in and client.user is not None:
            self._watcher.start()
            if not self._channels:
                self._run(self._load_channels)
        elif not signed_in or not self._active:
            self._watcher.stop()
        self._render()

    def _on_sub_tab(self, index: int) -> None:
        if self.tabs.widget(index) is self.admin_page:
            self.admin_page.refresh()  # every table, each time it is opened

    def _on_doc(self, doc: dict[str, Any]) -> None:
        self._doc = doc
        if doc.get("server_time"):
            self._hub_ahead = float(doc["server_time"]) - time.time()
        self.admin_page.show_power(doc)
        if not self._channels and doc.get("channels"):
            self._set_channels(list(doc["channels"]))
        self._render()

    def _on_claim_changed(self) -> None:
        session = self.claim_session
        held = set(session.resources)
        if held != self._held:  # a plain renew must not undo ticks waiting for Update
            self._held = held
            if held:
                self._ticked = set(held)
        if self._hub.claim_held != session.live:
            self._hub.claim_held = session.live
            self._hub.changed.emit()  # the Settings server choice follows the claim
        self.voicebots_page.render_all()
        self.overlay_page.render_all()
        self.autostream_page.render_all()
        self.threeview_page.render_all()
        self.nodes_page.render_all()
        self._render()

    # ── actions ────────────────────────────────────────────────────────────
    def _sign_in_clicked(self) -> None:
        if self._hub.signing_in:
            self._hub.cancel_sign_in()
        else:
            self._hub.sign_in()

    def _load_channels(self) -> None:
        self._pending_channels = list(self._hub.client.request("GET", "/channels")["channels"])

    def _claim_clicked(self) -> None:
        channel = self._channel.currentText()
        wanted = [r for r in self._resource_ids() if r in self._ticked]
        self._run(lambda: self.claim_session.create(channel, wanted))

    def _update_clicked(self) -> None:
        held = set(self.claim_session.resources)
        add = sorted(self._ticked - held)
        remove = sorted(held - self._ticked)
        self._run(lambda: self.claim_session.change(add, remove))

    def _release_clicked(self) -> None:
        self._run(self.claim_session.release)

    def _still_here_answered(self, yes: bool) -> None:
        session = self.claim_session
        self._run(session.still_here if yes else session.release_machines)

    def _run(self, call: Callable[[], object]) -> None:
        if self._call is not None:
            return
        self._message = ""
        self._pending_channels = []
        holder: dict[str, HubError] = {}

        def guarded() -> None:
            try:
                call()
            except HubError as exc:
                holder["error"] = exc
                raise

        self._call = HubCall(guarded)
        self._call.finished.connect(lambda: self._done(holder))
        self._call.start()
        self._render()

    def _done(self, holder: dict[str, HubError]) -> None:
        call, self._call = self._call, None
        if call is not None:
            call.wait()
            call.deleteLater()
        error = holder.get("error")
        if error is not None:
            self._message = conflict_text(error)
        elif call is not None and call.error:
            self._message = call.error
        if self._pending_channels:
            self._set_channels(self._pending_channels)
        self._render()

    def _set_channels(self, channels: list[str]) -> None:
        self._channels = channels
        self._channel.blockSignals(True)
        self._channel.clear()
        self._channel.addItems(channels)
        held = self.claim_session.claim
        if held is not None and held.get("channel") in channels:
            self._channel.setCurrentText(held["channel"])
        self._channel.blockSignals(False)

    # ── drawing ────────────────────────────────────────────────────────────
    def _resource_ids(self) -> list[str]:
        channel = self._channel.currentText()
        ids = ["voicebots"]
        if channel:
            ids += [f"overlay:{channel}", f"autostream:{channel}"]
        ids.append("threeview")
        entries = (self._doc or {}).get("resources", [])
        ids += [e["id"] for e in entries if str(e.get("id", "")).startswith("pov-node:")]
        return ids

    def _render(self) -> None:
        session = self.claim_session
        live = session.live
        busy = self._call is not None

        if session.state == RENEW_FAILING:
            self._banner.setText("Connection to the hub lost, retrying")
            self._banner.setStyleSheet(YELLOW)
        elif session.state == ENDED:
            idle = "(idle)" in session.end_reason  # the claim was only the nodes
            self._banner.setText(
                IDLE_RELEASED if idle else f"Your claim ended: {session.end_reason}"
            )
            self._banner.setStyleSheet(YELLOW if idle else RED)
        elif session.idle_released:
            self._banner.setText(IDLE_RELEASED)
            self._banner.setStyleSheet(YELLOW)
        self._banner.setVisible(session.state in (RENEW_FAILING, ENDED) or session.idle_released)
        self.still_here.ask(session.answer_by)
        for button in (self.still_here.yes, self.still_here.no):
            button.setEnabled(not busy)
        text, bad = claim_status(self._doc, session.resources)
        self._power.setText(text)
        self._power.setStyleSheet(RED if bad else YELLOW)
        self._power.setVisible(bool(text))

        if live and session.claim and self._channel.currentText() != session.claim["channel"]:
            self._channel.setCurrentText(session.claim["channel"])
        self._channel.setEnabled(not live and not busy)
        self._stale.setVisible(bool((self._doc or {}).get("nodes_stale_since")))
        self._render_resources()

        self._claim.setVisible(not live)
        self._claim.setEnabled(not busy and bool(self._ticked & set(self._resource_ids())))
        self._update.setVisible(live)
        self._update.setEnabled(not busy and self._ticked != set(session.resources))
        self._release.setVisible(live)
        self._release.setEnabled(not busy)
        self._note.setText(self._message)
        self._note.setVisible(bool(self._message))

    def _render_resources(self) -> None:
        ids = self._resource_ids()
        for rid in list(self._boxes):
            if rid not in ids:
                self._boxes.pop(rid).deleteLater()
        entries = {e.get("id"): e for e in (self._doc or {}).get("resources", [])}
        mine = self.claim_session.claim_id
        # What others hold, by kind: their AutoStream, on any channel, blocks the three-lane
        # view here, and their three-lane view blocks AutoStream.
        others = {
            str(rid).split(":", 1)[0]: (str(rid), entry["held_by"])
            for rid, entry in entries.items()
            if entry.get("held_by") and entry["held_by"].get("claim_id") != mine
        }
        for index, rid in enumerate(ids):
            box = self._boxes.get(rid)
            if box is None:
                box = QCheckBox()
                box.toggled.connect(lambda on, rid=rid: self._toggled(rid, on))
                self._boxes[rid] = box
            self._box_layout.insertWidget(index, box)
            entry = entries.get(rid, {})
            holder = entry.get("held_by")
            label, blocked = resource_label(rid), False
            if holder and holder.get("claim_id") != mine:
                label += f" (held by {holder.get('name')} on {holder.get('channel')})"
                blocked = True
            elif (against := rival(rid)) in others:
                other, by = others[against]
                label += f" ({resource_label(other)} is held by {by.get('name')} on "
                label += f"{by.get('channel')})"
                blocked = True
            elif entry.get("available") is False and rid not in self.claim_session.resources:
                label += " (offline)"
                blocked = True
            box.setText(label)
            box.setEnabled(not blocked and self._call is None)
            box.blockSignals(True)
            box.setChecked(rid in self._ticked and not blocked)
            box.blockSignals(False)

    def _toggled(self, rid: str, on: bool) -> None:
        if on:
            against = rival(rid)  # ticking one unticks the other
            self._ticked = {r for r in self._ticked if r.split(":", 1)[0] != against}
            self._ticked.add(rid)
        else:
            self._ticked.discard(rid)
        self._render()
