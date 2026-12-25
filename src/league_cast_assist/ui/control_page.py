"""The Control tab: claim a channel and its resources (contract §6), for producers."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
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
from shiboken6 import isValid

from league_cast_assist.config import AppSettings
from league_cast_assist.hub.claims import (
    ENDED,
    RENEW_FAILING,
    ClaimSession,
    resource_label,
)
from league_cast_assist.hub.errors import HubError
from league_cast_assist.hub.resources import ResourceWatcher
from league_cast_assist.overlay.publisher import LiveGame, OverlayPublisher
from league_cast_assist.ui.admin_page import AdminPage, is_admin
from league_cast_assist.ui.autostream_page import AutoStreamPage
from league_cast_assist.ui.hints import TODO, muted
from league_cast_assist.ui.hub_session import HubCall, HubSession
from league_cast_assist.ui.nodes_page import NodesPage
from league_cast_assist.ui.overlay_page import OverlayPage
from league_cast_assist.ui.power import StillHereDialog, claim_status
from league_cast_assist.ui.threeview_page import ThreeViewPage
from league_cast_assist.ui.voicebots_page import VoiceBotsPage

LOGGER = logging.getLogger(__name__)

YELLOW = "background:#5c4b00;color:#fff3c4;padding:6px;border-radius:4px;"
RED = "background:#5c1a1a;color:#ffd6d6;padding:6px;border-radius:4px;"
INDENT = 22  # as far as the text of a tick box
IDLE_RELEASED = (
    "The nodes were released because nobody answered whether they are still needed. "
    "Claim them again to go on."
)


RETRY_MS = 10_000  # while the hub cannot be reached
PER_CHANNEL = ("overlay", "autostream")

NODE = "pov-node"
NODES_NEEDED = {"autostream": 1, "threeview": 3}  # contract §5.2
NEEDS = {  # the permission that a claim asks for (contract §6.1)
    "voicebots": "voicebots:start",
    "overlay": "overlay:publish",
    "autostream": "leaguestream:solo",
    "threeview": "leaguestream:pov",
    NODE: "leaguestream:pov",
}
ABOUT = {
    "voicebots": "Lets the casters hear the teams' Discord voice, delayed to match the game.",
    "overlay": "Lets viewers hover over the champions on Twitch to see their details.",
    "autostream": "Streams a match to Twitch by itself, without your OBS. Uses 1 node.",
    "threeview": "Shows three players' screens side by side in your OBS. Uses 3 nodes.",
}
ABOUT_NODES = (
    "Nodes are the PCs that watch the match. They are picked for you when you tick "
    "AutoStream or Three-lane view."
)
TABS = (  # what the pointer shows on each sub-tab
    "Start here: reserve what you need for this stream",
    "The teams' voice for the casters",
    "What viewers can hover over on Twitch",
    "A stream that runs by itself",
    "Three players' screens in your OBS",
    "The PCs that watch the match, and what to do when one acts up",
    "Who may use what, and who is using it now",
)


def kind_of(resource: str) -> str:
    return resource.split(":", 1)[0]


def on_channel(resource: str, channel: str) -> str:
    """The same thing for another channel."""
    kind = kind_of(resource)
    return f"{kind}:{channel}" if kind in PER_CHANNEL else resource


def rival(resource: str) -> str | None:
    """AutoStream and the three-lane view never run together (contract §5.2)."""
    return {"autostream": "threeview", "threeview": "autostream"}.get(kind_of(resource))


def _tabs_for(resources: tuple[str, ...]) -> str:
    """The sub-tabs where the claim is used, in their order on screen."""
    kinds = {kind_of(r) for r in resources}
    names = [resource_label(k) for k in ("voicebots", "overlay", "autostream", "threeview")
             if k in kinds] or ["Nodes"]  # fmt: skip
    if len(names) == 1:
        return f"{names[0]} tab"
    return f"{', '.join(names[:-1])} or {names[-1]} tab"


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

    page_title = "Control"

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
        self._abouts: dict[str, QLabel] = {}
        self._blocked: set[str] = set()  # cannot be claimed now; the box says why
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
        # Under the sub-tabs, because these two matter on each of them. Above, everything would
        # move whenever one comes or goes, and a click would hit another button.
        self._power = QLabel()
        self._power.setTextFormat(Qt.TextFormat.PlainText)
        self._power.setWordWrap(True)
        self._banner = QLabel()  # a lost claim stops what every tab does
        self._banner.setTextFormat(Qt.TextFormat.PlainText)
        self._banner.setWordWrap(True)
        self._retry = QTimer(self)
        self._retry.setSingleShot(True)
        self._retry.setInterval(RETRY_MS)
        self._retry.timeout.connect(self._try_hub_again)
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
        for index, text in enumerate(TABS):
            self.tabs.setTabToolTip(index, text)
        self.tabs.currentChanged.connect(self._on_sub_tab)
        layout.addWidget(self.tabs, 1)
        layout.addWidget(self._power)
        layout.addWidget(self._banner)
        self._on_hub_changed()

    # ── layout ─────────────────────────────────────────────────────────────
    def _build_claim_tab(self) -> QWidget:
        self._stack = QStackedWidget()

        signed_out = QWidget()
        out_layout = QVBoxLayout(signed_out)
        out_layout.addStretch(1)
        why = muted(
            "Sign in to run the VoiceBots, the overlay, AutoStream and the three-lane view."
        )
        why.setAlignment(Qt.AlignmentFlag.AlignCenter)
        out_layout.addWidget(why)
        self._sign_in = QPushButton("Sign in with Discord")
        self._sign_in.clicked.connect(self._sign_in_clicked)
        out_layout.addWidget(self._sign_in, 0, Qt.AlignmentFlag.AlignCenter)
        self._sign_in_note = muted()
        self._sign_in_note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        out_layout.addWidget(self._sign_in_note)
        out_layout.addStretch(2)
        self._stack.addWidget(signed_out)

        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)
        layout.addWidget(
            muted(
                "Tick what you need for this stream and press Claim. It is then yours, and "
                "nobody else can change it, until you release it or close LCA."
            )
        )
        form = QFormLayout()
        self._channel = QComboBox()
        self._channel.setToolTip("The channel you are producing. Release first to change it.")
        self._channel.setPlaceholderText("Choose a channel")
        self._channel.currentIndexChanged.connect(lambda _i: self._channel_changed())
        form.addRow("Twitch channel", self._channel)
        layout.addLayout(form)

        box = QGroupBox("What do you need?")
        outer = QVBoxLayout(box)
        self._box_layout = QVBoxLayout()
        self._box_layout.setSpacing(2)
        outer.addLayout(self._box_layout)
        # The nodes belong to the two boxes above them, so they stand a step to the right.
        nodes = QVBoxLayout()
        nodes.setContentsMargins(INDENT, 6, 0, 0)
        nodes.setSpacing(4)
        self._node_row = QHBoxLayout()
        self._node_row.setSpacing(18)
        self._node_row.addStretch(1)
        nodes.addLayout(self._node_row)
        self._node_note = QLabel()
        self._node_note.setTextFormat(Qt.TextFormat.PlainText)
        self._node_note.setWordWrap(True)
        nodes.addWidget(self._node_note)
        outer.addLayout(nodes)
        layout.addWidget(box)
        self._stale = muted("The list of nodes may be out of date")
        layout.addWidget(self._stale)

        buttons = QHBoxLayout()
        self._claim = QPushButton("Claim")
        self._claim.setObjectName("TransportPrimary")
        self._claim.clicked.connect(self._claim_clicked)
        self._update = QPushButton("Save changes")
        self._update.setToolTip("Claims what you ticked and gives back what you unticked")
        self._update.clicked.connect(self._update_clicked)
        self._release = QPushButton("Release all")
        self._release.setToolTip(
            "Gives everything back. A stream that is running keeps running: "
            "stop it on its own tab first."
        )
        self._release.clicked.connect(self._release_clicked)
        for button in (self._claim, self._update, self._release):
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        self._next = muted()
        layout.addWidget(self._next)

        self._note = QLabel()
        self._note.setTextFormat(Qt.TextFormat.PlainText)
        self._note.setWordWrap(True)
        layout.addWidget(self._note)
        layout.addStretch(1)
        self._stack.addWidget(page)

        waiting = QWidget()
        wait_layout = QVBoxLayout(waiting)
        wait_layout.addStretch(1)
        self._waiting = muted()
        self._waiting.setAlignment(Qt.AlignmentFlag.AlignCenter)
        wait_layout.addWidget(self._waiting)
        wait_layout.addStretch(2)
        self._stack.addWidget(waiting)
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
        self._retry.stop()
        self._watcher.stop()
        self._publisher.close()
        self.claim_session.release_within(3)
        self.claim_session.close()

    def _on_hub_changed(self) -> None:
        client = self._hub.client
        signed_in = client.signed_in
        # Remembered from last time, but the hub has not confirmed it yet.
        unconfirmed = signed_in and client.user is None
        self._stack.setCurrentIndex(2 if unconfirmed else 1 if signed_in else 0)
        self._waiting.setText(
            f"{self._hub.error} Trying again by itself.\n"
            "Check your internet connection if this stays."
            if self._hub.error
            else "Connecting to the hub…"
        )
        if self._active and unconfirmed and not self._hub.busy:
            if not self._retry.isActive():
                self._retry.start()
        else:
            self._retry.stop()
        self._sign_in_note.setText(
            "Finish signing in in your browser…" if self._hub.signing_in else self._hub.error
        )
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

    def _try_hub_again(self) -> None:
        if self._hub.client.signed_in and self._hub.client.user is None:
            self._hub.resume()

    def _channel_changed(self) -> None:
        """What was ticked for the old channel is meant for the new one."""
        channel = self._channel.currentText()
        self._ticked = {on_channel(r, channel) for r in self._ticked}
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
        self._run(lambda: self.claim_session.create(channel, wanted), self._lead_on())

    def _update_clicked(self) -> None:
        held = set(self.claim_session.resources)
        add = sorted(self._ticked - held)
        remove = sorted(held - self._ticked)
        self._run(lambda: self.claim_session.change(add, remove), self._lead_on())

    def _release_clicked(self) -> None:
        self._run(self.claim_session.release)

    def _still_here_answered(self, yes: bool) -> None:
        session = self.claim_session
        self._run(session.still_here if yes else session.release_machines)

    def _lead_on(self) -> Callable[[], None]:
        """Whoever claims the three-lane view goes on there, at the step that comes next."""
        had = self.claim_session.holds("threeview")

        def go() -> None:
            if not had and self.claim_session.holds("threeview"):
                self.tabs.setCurrentWidget(self.threeview_page)
                self.threeview_page.lead_to_next_step()

        return go

    def _run(self, call: Callable[[], object], then: Callable[[], None] | None = None) -> None:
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
        self._call.finished.connect(lambda: self._done(holder, then))
        self._call.start()
        self._render()

    def _done(
        self, holder: dict[str, HubError], then: Callable[[], None] | None = None
    ) -> None:
        call, self._call = self._call, None
        if call is not None:
            call.wait()
            call.deleteLater()
        if not isValid(self):  # LCA was closed meanwhile
            return
        error = holder.get("error")
        if error is not None:
            self._message = conflict_text(error)
        elif call is not None and call.error:
            self._message = call.error
        if self._pending_channels:
            self._set_channels(self._pending_channels)
        self._render()
        if then is not None and not self._message:
            then()

    def _set_channels(self, channels: list[str]) -> None:
        self._channels = channels
        before = self._channel.currentText()
        self._channel.blockSignals(True)
        self._channel.clear()
        self._channel.addItems(channels)
        # Not chosen for the user: with one click too few they would be on the main channel.
        self._channel.setCurrentIndex(
            0 if len(channels) == 1 else channels.index(before) if before in channels else -1
        )
        held = self.claim_session.claim
        if held is not None and held.get("channel") in channels:
            self._channel.setCurrentText(held["channel"])
        self._channel.blockSignals(False)
        self._ticked = {on_channel(r, self._channel.currentText()) for r in self._ticked}

    # ── drawing ────────────────────────────────────────────────────────────
    def _resource_ids(self) -> list[str]:
        channel = self._channel.currentText()
        ids = ["voicebots", f"overlay:{channel}", f"autostream:{channel}", "threeview"]
        entries = (self._doc or {}).get("resources", [])
        ids += [e["id"] for e in entries if str(e.get("id", "")).startswith("pov-node:")]
        return ids

    def _render(self) -> None:
        session = self.claim_session
        live = session.live
        busy = self._call is not None

        if session.state == RENEW_FAILING:
            self._banner.setText(
                "Connection to the hub lost, trying again. You keep your claim for up to "
                "90 seconds."
            )
            self._banner.setStyleSheet(YELLOW)
        elif session.state == ENDED:
            idle = "(idle)" in session.end_reason  # the claim was only the nodes
            reason = session.end_reason.rstrip(".")
            self._banner.setText(
                IDLE_RELEASED
                if idle
                else f"Your claim ended: {reason}. Open the Claim tab and press Claim to take "
                "it again."
            )
            self._banner.setStyleSheet(YELLOW if idle else RED)
        elif session.idle_released:
            self._banner.setText(IDLE_RELEASED)
            self._banner.setStyleSheet(YELLOW)
        elif session.taken:
            names = ", ".join(resource_label(r) for r in session.taken)
            self._banner.setText(
                f"You may no longer use {names}, so it was given back. Ask an admin if that is "
                "wrong."
            )
            self._banner.setStyleSheet(YELLOW)
        self._banner.setVisible(
            session.state in (RENEW_FAILING, ENDED)
            or session.idle_released
            or bool(session.taken)
        )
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
        chosen = bool(self._channel.currentText())
        self._claim.setEnabled(
            not busy and chosen and bool(self._ticked & set(self._resource_ids()))
        )
        self._update.setVisible(live)
        changed = self._ticked != set(session.resources)
        self._update.setEnabled(not busy and changed)
        self._next.setText(
            "Not saved yet: press Save changes."
            if changed
            else f"Claimed. Next: open the {_tabs_for(session.resources)} above."
        )
        self._next.setStyleSheet(TODO if changed else "")
        self._next.setVisible(live)
        self._release.setVisible(live)
        self._release.setEnabled(not busy)
        note = self._message
        if not note and not live and self._channels and not chosen:
            note = "Choose the Twitch channel first."
        self._note.setText(note)
        self._note.setVisible(bool(note))

    def _render_resources(self) -> None:
        ids = self._resource_ids()
        for rid in list(self._boxes):
            if rid not in ids:
                self._boxes.pop(rid).deleteLater()
                if rid in self._abouts:
                    self._abouts.pop(rid).deleteLater()
        entries = {e.get("id"): e for e in (self._doc or {}).get("resources", [])}
        mine = self.claim_session.claim_id
        # What others hold, by kind: their AutoStream, on any channel, blocks the three-lane
        # view here, and their three-lane view blocks AutoStream.
        others = {
            str(rid).split(":", 1)[0]: (str(rid), entry["held_by"])
            for rid, entry in entries.items()
            if entry.get("held_by") and entry["held_by"].get("claim_id") != mine
        }
        user = self._hub.client.user
        nodes = [rid for rid in ids if kind_of(rid) == NODE]
        self._blocked = set()
        for index, rid in enumerate(ids):
            kind = kind_of(rid)
            box = self._boxes.get(rid)
            if box is None:
                box = QCheckBox()
                box.toggled.connect(lambda on, rid=rid: self._toggled(rid, on))
                self._boxes[rid] = box
                if kind in ABOUT:
                    about = self._abouts[rid] = muted(ABOUT[kind])
                    about.setContentsMargins(INDENT, 0, 0, 8)
            if kind == NODE:
                self._node_row.insertWidget(nodes.index(rid), box)
            else:
                self._box_layout.insertWidget(2 * index, box)
                self._box_layout.insertWidget(2 * index + 1, self._abouts[rid])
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
            elif (
                user is not None
                and NEEDS[kind] not in user.scopes
                and rid not in self.claim_session.resources
            ):
                # The nodes come with the three-lane view, which says it already.
                label += "" if kind == NODE else " (ask an admin for permission)"
                blocked = True
            elif entry.get("available") is False and rid not in self.claim_session.resources:
                label += " (offline)"
                blocked = True
            if blocked:
                self._blocked.add(rid)
            box.setText(label)
            box.setEnabled(not blocked and self._call is None)
            box.blockSignals(True)
            box.setChecked(rid in self._ticked and not blocked)
            box.blockSignals(False)
        # Taken by somebody else after it was ticked: it would make the whole claim fail.
        gone = {r for r in self._ticked if r in self._blocked}
        gone -= set(self.claim_session.resources)
        if gone:
            self._ticked -= gone
            if any(kind_of(r) in NODES_NEEDED for r in gone):
                self._pick_nodes()
            for rid, box in self._boxes.items():
                box.blockSignals(True)
                box.setChecked(rid in self._ticked)
                box.blockSignals(False)
        text, todo = self._about_nodes(nodes)
        self._node_note.setText(text)
        self._node_note.setStyleSheet(TODO if todo else "color:#9aa4b2;")

    @property
    def _mode(self) -> str | None:
        """Which of the two that need nodes is ticked."""
        return next((k for r in self._ticked if (k := kind_of(r)) in NODES_NEEDED), None)

    def _about_nodes(self, nodes: list[str]) -> tuple[str, bool]:
        """What to say below the nodes, and whether something is missing."""
        mode = self._mode
        if mode is None:
            return ABOUT_NODES, False
        need, name = NODES_NEEDED[mode], resource_label(mode)
        picked = sum(self._boxes[rid].isChecked() for rid in nodes)
        if picked < need:
            free = len(set(nodes) - self._blocked)
            text = f"{name} needs {need} node{'s' if need > 1 else ''}, and {picked} "
            text += "is" if picked == 1 else "are"
            text += " ticked."
            if free < need:
                text += f" Only {free} can be used now." if free else " None can be used now."
            return text, True
        if picked > need:
            return f"{name} uses only {need}. Untick the rest, so others can use them.", True
        return f"Picked for {name}.", False

    def _pick_nodes(self) -> None:
        """Exactly as many nodes as the ticked mode uses, first those ticked already."""
        nodes = [r for r in self._resource_ids() if kind_of(r) == NODE]
        usable = [r for r in nodes if r not in self._blocked]
        usable.sort(key=lambda r: r not in self._ticked)  # keeps the order otherwise
        self._ticked -= set(nodes)
        self._ticked |= set(usable[: NODES_NEEDED.get(self._mode or "", 0)])

    def _toggled(self, rid: str, on: bool) -> None:
        if on:
            against = rival(rid)  # ticking one unticks the other
            self._ticked = {r for r in self._ticked if kind_of(r) != against}
            self._ticked.add(rid)
        else:
            self._ticked.discard(rid)
        if kind_of(rid) in NODES_NEEDED:  # the nodes follow it, and can be changed after
            self._pick_nodes()
        self._render()
