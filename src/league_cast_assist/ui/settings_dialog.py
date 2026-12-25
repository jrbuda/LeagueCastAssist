from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.config import AppSettings, music_db_path
from league_cast_assist.data.playback_sync import describe_playback_control
from league_cast_assist.models import MatchState
from league_cast_assist.music.paths import media_root
from league_cast_assist.ui.comms import (
    DISPLAY_MODE_HELP,
    DISPLAY_MODES,
    POPUP_CORNERS,
)
from league_cast_assist.ui.hints import show_trouble
from league_cast_assist.ui.hub_session import HubSession
from league_cast_assist.ui.media_download_dialog import MediaDownloadDialog
from league_cast_assist.ui.roles import RoleButtons, shows_hub
from league_cast_assist.ui.workers import (
    StaticDataDownloadWorker,
    start_static_data_download_worker,
)


class SettingsDialog(QDialog):
    def __init__(
        self,
        settings: AppSettings,
        state: MatchState,
        parent=None,  # noqa: ANN001
        hub: HubSession | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings.model_copy(deep=True)
        self._media_changed = False
        self.sync_requested = False
        self.setWindowTitle("LeagueCastAssist Settings")
        self.resize(760, 680)

        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        self._tabs = QTabWidget()
        self._tabs.setObjectName("SettingsTabs")
        self._tabs.addTab(self._build_assets_tab(), "Game data")
        self._tabs.addTab(self._build_interface_tab(state), "Interface")
        self._tabs.addTab(self._build_music_tab(), "Music")
        self._tabs.addTab(self._build_focus_tab(), "Auto-switch")
        self._tabs.addTab(self._build_telestrator_tab(), "Telestrator")
        self._tabs.addTab(self._build_catalog_tab(), "Music library")
        self._hub = hub
        if hub is not None:
            self._hub_tab = self._build_hub_tab()
            self._tabs.addTab(self._hub_tab, "Account")
            self._role_buttons.role_changed.connect(self._show_hub_tab)
            self._show_hub_tab()
            hub.changed.connect(self._refresh_hub)
            # A sign-in waiting for the browser has no way to be cancelled once this closes.
            self.finished.connect(hub.cancel_sign_in)
            self.finished.connect(lambda: hub.changed.disconnect(self._refresh_hub))
            self._refresh_hub()
        layout.addWidget(self._tabs, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    # ── Assets ─────────────────────────────────────────────────────────────
    def _build_assets_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        layout.addWidget(QLabel("Pictures of champions, abilities and items"))
        self._local_assets = QRadioButton("Keep them on this PC: faster during a stream")
        self._remote_assets = QRadioButton(
            "Load them from the internet every time: uses no disk space"
        )
        self._local_assets.setChecked(self.settings.assets.mode == "local")
        self._remote_assets.setChecked(self.settings.assets.mode == "remote")
        layout.addWidget(self._local_assets)
        layout.addWidget(self._remote_assets)

        download_row = QHBoxLayout()
        self._download_all_button = QPushButton("Download everything now")
        self._download_all_button.setToolTip(
            "LCA downloads what a match needs when it needs it. This gets every champion "
            "and item at once, so nothing has to load during a stream."
        )
        self._download_all_button.clicked.connect(self._download_all_in_game_data)
        download_row.addWidget(self._download_all_button)
        self._download_status = QLabel("")
        self._download_status.setObjectName("Muted")
        download_row.addWidget(self._download_status, stretch=1)
        layout.addLayout(download_row)

        self._download_progress = QProgressBar()
        self._download_progress.setVisible(False)
        layout.addWidget(self._download_progress)

        self._download_thread = None
        self._download_worker: StaticDataDownloadWorker | None = None
        layout.addStretch(1)
        return page

    # ── Interface ──────────────────────────────────────────────────────────
    def _build_interface_tab(self, state: MatchState) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        role_box = QGroupBox("I am a…")
        role_layout = QVBoxLayout(role_box)
        self._role_buttons = RoleButtons(self.settings.ui.role, role_box)
        role_layout.addWidget(self._role_buttons)
        layout.addWidget(role_box)

        self._hover_to_describe = QCheckBox(
            "Point at an ability or item to see what it does, without a click"
        )
        self._hover_to_describe.setChecked(self.settings.ui.hover_to_describe)
        layout.addWidget(self._hover_to_describe)

        self._league_playback = QCheckBox("Keep League's playback control switched on")
        self._league_playback.setToolTip(
            "Needed for “Sync clock with producer”. LCA changes one line (EnableReplayApi) in "
            "League's settings file.\nWithout the tick LCA leaves that file alone; it does "
            "not switch the setting off again."
        )
        self._league_playback.setChecked(bool(self.settings.league_playback))
        layout.addWidget(self._league_playback)
        self.league_playback_state = QLabel(describe_playback_control())
        self.league_playback_state.setObjectName("Muted")
        layout.addWidget(self.league_playback_state)

        form = QFormLayout()
        self._blue_team = QLineEdit(self.settings.team_name_overrides.get("blue", ""))
        self._blue_team.setPlaceholderText(state.blue_team.display_name)
        self._red_team = QLineEdit(self.settings.team_name_overrides.get("red", ""))
        self._red_team.setPlaceholderText(state.red_team.display_name)
        form.addRow("Blue team name", self._blue_team)
        form.addRow("Red team name", self._red_team)
        layout.addLayout(form)

        players_box = QGroupBox("Player names")
        players_layout = QVBoxLayout(players_box)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        inner_layout = QFormLayout(inner)
        self._player_edits: dict[str, QLineEdit] = {}
        for player in state.players:
            edit = QLineEdit(self.settings.player_name_overrides.get(player.stable_key, ""))
            edit.setPlaceholderText(player.display_name)
            self._player_edits[player.stable_key] = edit
            inner_layout.addRow(player.display_name, edit)
        if not state.players:
            empty = QLabel("The players appear here once a match is open.")
            empty.setObjectName("Muted")
            inner_layout.addRow(empty)
        scroll.setWidget(inner)
        players_layout.addWidget(scroll)
        layout.addWidget(players_box, 1)

        hint = QLabel("Leave a name empty to use the one from League.")
        hint.setObjectName("Muted")
        layout.addWidget(hint)
        return page

    # ── Music ──────────────────────────────────────────────────────────────
    def _build_music_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        playback_box = QGroupBox("Playback")
        playback = QFormLayout(playback_box)
        self._volume = QSpinBox()
        self._volume.setRange(0, 100)
        self._volume.setValue(self.settings.music.volume)
        self._volume.setSuffix(" %")
        playback.addRow("Volume", self._volume)

        self._volume_curve = QComboBox()
        for value, label in (
            ("linear", "Linear"),
            ("squared", "Squared"),
            ("db40", "Natural (recommended)"),
            ("db60", "Natural, finest at low volume"),
        ):
            self._volume_curve.addItem(label, value)
        index = self._volume_curve.findData(self.settings.music.volume_curve)
        self._volume_curve.setCurrentIndex(index if index >= 0 else 2)
        self._volume_curve.setToolTip(
            "How fast the music gets louder along the slider. The natural ones move "
            "slowly at the quiet end, where the ear is most sensitive."
        )
        playback.addRow("Volume slider feel", self._volume_curve)

        fade_row = QWidget()
        fade_layout = QHBoxLayout(fade_row)
        fade_layout.setContentsMargins(0, 0, 0, 0)
        self._fade = QCheckBox("Fade in/out on pause and track change")
        self._fade.setChecked(self.settings.music.fade_enabled)
        fade_layout.addWidget(self._fade)
        self._fade_ms = QSpinBox()
        self._fade_ms.setRange(40, 1000)
        self._fade_ms.setSingleStep(20)
        self._fade_ms.setValue(self.settings.music.fade_ms)
        self._fade_ms.setSuffix(" ms")
        fade_layout.addWidget(self._fade_ms)
        fade_layout.addStretch(1)
        playback.addRow("", fade_row)

        self._autoplay = QCheckBox(
            "Go on with random tracks after a one-tap track"
        )
        self._autoplay.setChecked(self.settings.music.autoplay_after_manual)
        playback.addRow("", self._autoplay)

        self._overlay = QCheckBox("Show the \u201cNow Playing\u201d window for OBS (500×200)")
        self._overlay.setChecked(self.settings.music.overlay_enabled)
        playback.addRow("", self._overlay)
        overlay_note = QLabel(
            "In OBS, add a Window Capture of this window to show the song on stream. "
            "While it is off, that source stays empty."
        )
        overlay_note.setObjectName("Muted")
        overlay_note.setWordWrap(True)
        playback.addRow("", overlay_note)
        self._strip = QCheckBox("Show the music strip on the Match page")
        self._strip.setChecked(self.settings.music.in_match_strip)
        playback.addRow("", self._strip)

        self._stream_only = QCheckBox("Send music to the stream only (I won't hear it)")
        self._stream_only.setToolTip(
            "Routes music to a virtual audio device that OBS captures and keeps it "
            "out of your speakers."
        )
        self._stream_only.setChecked(self.settings.music.stream_only)
        playback.addRow("", self._stream_only)
        stream_note = QLabel(
            "This needs a virtual audio device, such as the free VB-Cable. LCA picks it by "
            "itself; in OBS, add an Audio Output Capture of the same device. Choose the "
            "device on the Music page."
        )
        stream_note.setObjectName("Muted")
        stream_note.setWordWrap(True)
        playback.addRow("", stream_note)

        layout.addWidget(playback_box)

        folder_box = QGroupBox("Media folder")
        folder = QVBoxLayout(folder_box)
        folder_row = QHBoxLayout()
        self._media_dir = QLineEdit(self.settings.music.media_dir)
        self._media_dir.setPlaceholderText(str(media_root(self.settings)))
        folder_row.addWidget(self._media_dir, 1)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse_media_dir)
        folder_row.addWidget(browse)
        open_button = QPushButton("Open")
        open_button.clicked.connect(self._open_media_dir)
        folder_row.addWidget(open_button)
        folder.addLayout(folder_row)
        folder_hint = QLabel(
            "Leave blank to use assets/media beside the app. Tracks live in "
            "music/ and artwork in artwork/ inside that folder."
        )
        folder_hint.setObjectName("Muted")
        folder_hint.setWordWrap(True)
        folder.addWidget(folder_hint)
        layout.addWidget(folder_box)
        layout.addStretch(1)
        return page

    # ── Focus ──────────────────────────────────────────────────────────────
    def _build_focus_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        intro = QLabel("LCA can switch to the right page by itself, so your hands stay free.")
        intro.setObjectName("Muted")
        layout.addWidget(intro)
        idle_box = QGroupBox("When no match is running")
        idle = QVBoxLayout(idle_box)
        self._show_music_when_idle = QCheckBox("Show the Music page")
        self._show_music_when_idle.setChecked(self.settings.focus.show_music_when_idle)
        idle.addWidget(self._show_music_when_idle)
        self._raise_music_when_idle = QCheckBox("Bring the window to the front")
        self._raise_music_when_idle.setChecked(self.settings.focus.raise_music_when_idle)
        idle.addWidget(self._raise_music_when_idle)
        idle_form = QFormLayout()
        self._idle_delay = QSpinBox()
        self._idle_delay.setRange(0, 120)
        self._idle_delay.setValue(int(self.settings.focus.idle_return_delay_seconds))
        self._idle_delay.setSuffix(" s")
        self._idle_delay.setToolTip(
            "So that a loading screen or a reconnect does not switch the page"
        )
        idle_form.addRow("Wait this long first", self._idle_delay)
        idle.addLayout(idle_form)
        layout.addWidget(idle_box)

        game_box = QGroupBox("When a match starts")
        game = QVBoxLayout(game_box)
        self._show_match_in_game = QCheckBox("Show the Match page")
        self._show_match_in_game.setChecked(self.settings.focus.show_match_in_game)
        game.addWidget(self._show_match_in_game)
        self._raise_match_in_game = QCheckBox("Bring the window to the front")
        self._raise_match_in_game.setChecked(self.settings.focus.raise_match_in_game)
        game.addWidget(self._raise_match_in_game)
        layout.addWidget(game_box)

        auto_box = QGroupBox("Break music")
        auto = QVBoxLayout(auto_box)
        auto_row = QHBoxLayout()
        self._auto_start = QCheckBox("Start music by itself when a match ends, after")
        self._auto_start.setChecked(self.settings.music.auto_start_on_game_end)
        auto_row.addWidget(self._auto_start)
        self._auto_start_delay = QSpinBox()
        self._auto_start_delay.setRange(0, 600)
        self._auto_start_delay.setValue(int(self.settings.music.auto_start_delay_seconds))
        self._auto_start_delay.setSuffix(" s")
        auto_row.addWidget(self._auto_start_delay)
        auto_row.addStretch(1)
        auto.addLayout(auto_row)
        auto_hint = QLabel(
            "The same as pressing Start Break on the Music page. If a new match starts "
            "first, nothing plays."
        )
        auto_hint.setObjectName("Muted")
        auto_hint.setWordWrap(True)
        auto.addWidget(auto_hint)
        layout.addWidget(auto_box)
        layout.addStretch(1)
        return page

    # ── Telestrator messages ───────────────────────────────────────────────
    def _build_telestrator_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        identity = QGroupBox("Your name in the room")
        identity_form = QFormLayout(identity)
        self._producer_name = QLineEdit(self.settings.telestrator.producer_name)
        self._producer_name.setPlaceholderText("blank → producer1, producer2, …")
        self._producer_name.setToolTip(
            "Shown beside your messages. A caster's drawing name is used first "
            "when that is set."
        )
        identity_form.addRow("Producer name", self._producer_name)
        identity_note = QLabel(
            "The name others see beside your messages. When two people use the same "
            "name, they get a number."
        )
        identity_note.setObjectName("Muted")
        identity_note.setWordWrap(True)
        identity_form.addRow("", identity_note)
        layout.addWidget(identity)

        notice = QGroupBox("Incoming messages")
        notice_layout = QVBoxLayout(notice)
        form = QFormLayout()
        self._message_display = QComboBox()
        for value, label in DISPLAY_MODES:
            self._message_display.addItem(label, value)
        index = self._message_display.findData(
            self.settings.telestrator.message_display
        )
        self._message_display.setCurrentIndex(index if index >= 0 else 0)
        self._message_display.currentIndexChanged.connect(
            self._refresh_message_controls
        )
        form.addRow("Show them as", self._message_display)

        self._message_corner = QComboBox()
        for value, label in POPUP_CORNERS:
            self._message_corner.addItem(label, value)
        corner_index = self._message_corner.findData(
            self.settings.telestrator.message_popup_corner
        )
        self._message_corner.setCurrentIndex(corner_index if corner_index >= 0 else 0)
        form.addRow("Corner card position", self._message_corner)

        self._message_seconds = QSpinBox()
        self._message_seconds.setRange(3, 30)
        self._message_seconds.setValue(
            int(self.settings.telestrator.message_popup_seconds)
        )
        self._message_seconds.setSuffix(" s")
        self._message_seconds.setToolTip(
            "The card stays a little longer while the pointer is over it."
        )
        form.addRow("Hide the card after", self._message_seconds)
        notice_layout.addLayout(form)

        self._message_help = QLabel()
        self._message_help.setObjectName("Muted")
        self._message_help.setWordWrap(True)
        notice_layout.addWidget(self._message_help)

        self._message_capture = QCheckBox("Keep message popups out of OBS / screen capture")
        self._message_capture.setChecked(
            self.settings.telestrator.message_hide_from_capture
        )
        self._message_capture.setToolTip(
            "You see the card on your screen, but OBS does not record it. "
            "Turn this off if you want messages on the stream."
        )
        notice_layout.addWidget(self._message_capture)
        layout.addWidget(notice)

        note = QLabel(
            "This is only for this PC. To try the styles, use Preview on the "
            "Messages tab of the Telestrator page."
        )
        note.setObjectName("Muted")
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addStretch(1)

        self._refresh_message_controls()
        return page

    def _refresh_message_controls(self) -> None:
        mode = str(self._message_display.currentData() or "corner")
        self._message_help.setText(DISPLAY_MODE_HELP.get(mode, ""))
        corner_visible = mode in ("corner", "both")
        self._message_corner.setEnabled(corner_visible)
        self._message_seconds.setEnabled(corner_visible)
        self._message_capture.setEnabled(corner_visible)

    # ── Media server ───────────────────────────────────────────────────────
    def _build_catalog_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        server = QGroupBox("Advanced: change these only when somebody tells you to")
        form = QFormLayout(server)
        self._catalog_url = QLineEdit(self.settings.catalog.base_url)
        self._catalog_url.setPlaceholderText("https://lca.budaslounge.com")
        form.addRow("Server address", self._catalog_url)
        self._catalog_manifest = QLineEdit(self.settings.catalog.manifest)
        self._catalog_manifest.setPlaceholderText("music/manifest.json")
        form.addRow("Track list file", self._catalog_manifest)

        self._sync_on_launch = QCheckBox("Look for new music when LCA starts")
        self._sync_on_launch.setChecked(self.settings.catalog.sync_on_launch)
        self._sync_on_launch.setToolTip(
            "Downloads only what is new or changed. While a match is running it waits."
        )
        layout.addWidget(self._sync_on_launch)

        hint = QLabel(
            "Everyone gets the same tracks and artwork from one shared library. "
            "A track that is taken out of it is not deleted here: it moves to "
            "assets/media/_orphaned."
        )
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        row = QHBoxLayout()
        self._sync_now = QPushButton("Sync now")
        self._sync_now.setToolTip("Saves these settings and looks for new music right away")
        self._sync_now.clicked.connect(self._request_sync_now)
        row.addWidget(self._sync_now)
        self._media_button = QPushButton("Check and repair files…")
        self._media_button.clicked.connect(self._open_media_dialog)
        row.addWidget(self._media_button)
        open_folder = QPushButton("Open media folder")
        open_folder.clicked.connect(self._open_media_dir)
        row.addWidget(open_folder)
        row.addStretch(1)
        layout.addLayout(row)

        layout.addWidget(server)
        self._media_status = QLabel(f"Local folder: {media_root(self.settings)}")
        self._media_status.setObjectName("Muted")
        self._media_status.setWordWrap(True)
        layout.addWidget(self._media_status)
        layout.addStretch(1)
        return page

    # ── Hub ────────────────────────────────────────────────────────────────
    def _build_hub_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        row = QHBoxLayout()
        self._hub_status = QLabel()
        self._hub_status.setTextFormat(Qt.TextFormat.PlainText)
        row.addWidget(self._hub_status, 1)
        self._hub_button = QPushButton()
        self._hub_button.setAutoDefault(False)
        self._hub_button.clicked.connect(self._hub_clicked)
        row.addWidget(self._hub_button)
        layout.addLayout(row)

        self._hub_server_row = QWidget()
        server_layout = QFormLayout(self._hub_server_row)
        server_layout.setContentsMargins(0, 0, 0, 0)
        self._hub_server = QComboBox()
        self._hub_server.activated.connect(self._hub_server_picked)
        server_layout.addRow("Discord server", self._hub_server)
        self._hub_server_note = QLabel("Release your claim on the Control tab to change this.")
        self._hub_server_note.setObjectName("Muted")
        server_layout.addRow("", self._hub_server_note)
        layout.addWidget(self._hub_server_row)

        self._hub_error = QLabel()
        self._hub_error.setTextFormat(Qt.TextFormat.PlainText)
        self._hub_error.setWordWrap(True)
        layout.addWidget(self._hub_error)

        note = QLabel("Signing in and out takes effect right away, without pressing OK.")
        note.setObjectName("Muted")
        note.setWordWrap(True)
        layout.addWidget(note)

        advanced = QGroupBox("Advanced")
        feed = QFormLayout(advanced)
        self._threeview_port = QSpinBox()
        self._threeview_port.setRange(1024, 65535)
        self._threeview_port.setValue(self.settings.threeview.port)
        self._threeview_port.setToolTip(
            "Part of the three-lane view's address in OBS. Change it only when another "
            "program on this PC uses it, and copy the new address to OBS."
        )
        feed.addRow("Three-lane view port", self._threeview_port)
        layout.addWidget(advanced)
        layout.addStretch(1)
        return page

    def _show_hub_tab(self) -> None:
        visible = shows_hub(self._role_buttons.role())
        self._tabs.setTabVisible(self._tabs.indexOf(self._hub_tab), visible)

    def _refresh_hub(self) -> None:
        hub = self._hub
        if hub is None:
            return
        client = hub.client
        if hub.signing_in:
            self._hub_status.setText("Finish signing in in your browser…")
            self._hub_button.setText("Cancel")
        elif client.signed_in:
            self._hub_status.setText(f"Signed in as {client.user_name or client.user_id}")
            self._hub_button.setText("Sign out")
        else:
            self._hub_status.setText("Not signed in")
            self._hub_button.setText("Sign in")
        self._hub_button.setEnabled(hub.signing_in or not hub.busy)
        self._hub_error.setText(hub.error)
        self._hub_error.setVisible(bool(hub.error))

        # Most people have one server and must not learn that others exist.
        user = client.user
        servers = client.servers
        self._hub_server.clear()
        if user is not None and len(servers) > 1:
            for server in servers:
                self._hub_server.addItem(server.name, server.id)
            self._hub_server.setCurrentIndex(self._hub_server.findData(user.server))
        self._hub_server.setEnabled(not hub.busy and not hub.claim_held)
        self._hub_server_note.setVisible(hub.claim_held)
        self._hub_server_row.setVisible(self._hub_server.count() > 0)

    def _hub_clicked(self) -> None:
        hub = self._hub
        if hub is None:
            return
        if hub.signing_in:
            hub.cancel_sign_in()
        elif hub.client.signed_in:
            hub.sign_out()
        else:
            hub.sign_in()

    def _hub_server_picked(self, _index: int) -> None:
        user = self._hub.client.user if self._hub is not None else None
        picked = self._hub_server.currentData()
        if user is not None and picked != user.server:
            self._hub.switch_server(picked)

    def _request_sync_now(self) -> None:
        """Close with the settings saved and let the shell start the sync."""
        self.sync_requested = True
        self.accept()

    # ── actions ────────────────────────────────────────────────────────────
    def _browse_media_dir(self) -> None:
        start = self._media_dir.text().strip() or str(media_root(self.settings))
        chosen = QFileDialog.getExistingDirectory(self, "Choose the media folder", start)
        if chosen:
            self._media_dir.setText(chosen)
            self._media_changed = True

    def _open_media_dir(self) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        folder = Path(self._media_dir.text().strip() or media_root(self.settings))
        if not folder.is_dir():
            QMessageBox.information(
                self, "Media folder", f"That folder does not exist yet:\n{folder}"
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _open_media_dialog(self) -> None:
        self._accept_settings_without_closing()
        hub = self._hub.client if self._hub is not None else None
        dialog = MediaDownloadDialog(self.settings, music_db_path(), self, hub)
        if dialog.exec():
            self.settings = dialog.settings
            self._catalog_url.setText(self.settings.catalog.base_url)
            self._catalog_manifest.setText(self.settings.catalog.manifest)
        self.settings.catalog.base_url = self._catalog_url.text().strip()
        self.settings.catalog.manifest = (
            self._catalog_manifest.text().strip() or "manifest.json"
        )

    # ── CommunityDragon download (unchanged behaviour) ──────────────────────
    def reject(self) -> None:
        if self._download_in_progress():
            self._cancel_download()
            return
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: ANN001, N802
        if self._download_in_progress():
            self._cancel_download()
            event.ignore()
            return
        super().closeEvent(event)

    def _cancel_download(self) -> None:
        if self._download_worker is not None:
            self._download_status.setText("Cancelling CommunityDragon download")
            self._download_worker.cancel()

    def _download_all_in_game_data(self) -> None:
        if self._download_in_progress():
            return

        self._accept_settings_without_closing()
        self.settings.assets.mode = "local"
        self._local_assets.setChecked(True)
        self._remote_assets.setChecked(False)
        self._download_all_button.setEnabled(False)
        self._download_status.setText("Starting CommunityDragon download")
        self._download_progress.setVisible(True)
        self._download_progress.setRange(0, 0)
        self._download_progress.setValue(0)

        self._download_thread, self._download_worker = start_static_data_download_worker(
            self.settings.model_copy(deep=True)
        )
        self._download_worker.progress_updated.connect(self._update_download_progress)
        self._download_worker.status_updated.connect(self._download_status.setText)
        self._download_worker.failed.connect(self._show_download_failure)
        self._download_worker.finished.connect(self._download_finished)
        self._download_thread.finished.connect(self._download_thread_finished)
        self._download_thread.start()

    def _update_download_progress(self, message: str, current: int, total: int) -> None:
        if not message and total <= 0:
            self._download_progress.setVisible(False)
            return
        self._download_status.setText(message)
        self._download_progress.setVisible(True)
        if total > 0:
            self._download_progress.setRange(0, total)
            self._download_progress.setValue(current)
        else:
            self._download_progress.setRange(0, 0)

    def _show_download_failure(self, traceback_text: str) -> None:
        if "Static data operation cancelled" in traceback_text:
            self._download_status.setText("CommunityDragon download cancelled")
            return
        self._download_status.setText("CommunityDragon download failed")
        show_trouble(self, "CommunityDragon Download Failed", traceback_text)

    def _download_finished(self) -> None:
        self._download_all_button.setEnabled(True)
        if self._download_status.text() not in {
            "CommunityDragon download failed",
            "CommunityDragon download cancelled",
        }:
            self._download_status.setText("All in-game CommunityDragon data downloaded")

    def _download_thread_finished(self) -> None:
        if self._download_thread is not None:
            self._download_thread.deleteLater()
        self._download_thread = None
        self._download_worker = None

    def _download_in_progress(self) -> bool:
        return self._download_thread is not None and self._download_thread.isRunning()

    # ── accept ─────────────────────────────────────────────────────────────
    def _accept(self) -> None:
        if self._download_in_progress():
            self._cancel_download()
            return
        self._accept_settings_without_closing()
        self.accept()

    def _accept_settings_without_closing(self) -> None:
        self.settings.assets.mode = "local" if self._local_assets.isChecked() else "remote"
        self.settings.ui.hover_to_describe = self._hover_to_describe.isChecked()
        self.settings.ui.role = self._role_buttons.role()
        # Not ticked by somebody who was never asked is no answer yet.
        if self._league_playback.isChecked() or self.settings.league_playback is not None:
            self.settings.league_playback = self._league_playback.isChecked()

        self.settings.team_name_overrides = {}
        if self._blue_team.text().strip():
            self.settings.team_name_overrides["blue"] = self._blue_team.text().strip()
        if self._red_team.text().strip():
            self.settings.team_name_overrides["red"] = self._red_team.text().strip()

        self.settings.player_name_overrides = {
            key: edit.text().strip()
            for key, edit in self._player_edits.items()
            if edit.text().strip()
        }

        music = self.settings.music
        music.volume = int(self._volume.value())
        music.volume_curve = str(self._volume_curve.currentData())
        music.fade_enabled = self._fade.isChecked()
        music.fade_ms = int(self._fade_ms.value())
        music.autoplay_after_manual = self._autoplay.isChecked()
        music.overlay_enabled = self._overlay.isChecked()
        music.in_match_strip = self._strip.isChecked()
        music.stream_only = self._stream_only.isChecked()
        if music.stream_only:
            music.monitor_enabled = False
        new_media_dir = self._media_dir.text().strip()
        if new_media_dir != music.media_dir:
            self._media_changed = True
        music.media_dir = new_media_dir
        music.auto_start_on_game_end = self._auto_start.isChecked()
        music.auto_start_delay_seconds = float(self._auto_start_delay.value())

        focus = self.settings.focus
        focus.show_music_when_idle = self._show_music_when_idle.isChecked()
        focus.raise_music_when_idle = self._raise_music_when_idle.isChecked()
        focus.show_match_in_game = self._show_match_in_game.isChecked()
        focus.raise_match_in_game = self._raise_match_in_game.isChecked()
        focus.idle_return_delay_seconds = float(self._idle_delay.value())

        self.settings.catalog.base_url = self._catalog_url.text().strip()
        self.settings.catalog.manifest = (
            self._catalog_manifest.text().strip() or "music/manifest.json"
        )
        self.settings.catalog.sync_on_launch = self._sync_on_launch.isChecked()

        telestrator = self.settings.telestrator
        telestrator.producer_name = self._producer_name.text().strip()
        telestrator.message_display = str(self._message_display.currentData())
        telestrator.message_popup_corner = str(self._message_corner.currentData())
        telestrator.message_popup_seconds = int(self._message_seconds.value())
        telestrator.message_hide_from_capture = self._message_capture.isChecked()
        if self._hub is not None:
            self.settings.threeview.port = self._threeview_port.value()
        self.settings.first_launch_complete = True

    @property
    def media_changed(self) -> bool:
        return self._media_changed

    def keyPressEvent(self, event) -> None:  # noqa: ANN001, N802
        if event.key() == Qt.Key.Key_Escape and self._download_in_progress():
            self._cancel_download()
            return
        super().keyPressEvent(event)
