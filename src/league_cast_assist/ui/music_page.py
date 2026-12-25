from __future__ import annotations

import random
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtMultimedia import QMediaDevices
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from league_cast_assist.config import AppSettings
from league_cast_assist.music import devices, selection
from league_cast_assist.music.library import MusicLibrary
from league_cast_assist.music.models import Song
from league_cast_assist.music.paths import resolve_media
from league_cast_assist.music.playback import PlaybackEngine

ARTWORK_SIZE = 88


def clock(ms: int) -> str:
    seconds = max(0, int(ms) // 1000)
    return f"{seconds // 60}:{seconds % 60:02d}"


class MusicPage(QWidget):
    """Producer page: now-playing, transport, library and one-tap tracks."""

    page_title = "Music"
    track_changed = Signal(object)
    status_message = Signal(str)
    settings_changed = Signal()
    request_media_download = Signal()
    request_settings = Signal()
    request_sign_in = Signal()

    def __init__(
        self,
        settings: AppSettings,
        library: MusicLibrary,
        engine: PlaybackEngine,
        media_root: Path,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("MusicPage")
        self._settings = settings
        self._library = library
        self._engine = engine
        self._media_root = media_root
        self._current: Song | None = None
        self._pending_song_id: int | None = None
        self._rows: list[Song] = []
        self._build_ui()
        self._connect_engine()
        self.refresh_all()

    # ── construction ───────────────────────────────────────────────────────
    def _build_sign_in_bar(self) -> QFrame:
        """Shown while signed out: music sync needs the hub sign-in (contract §11.4)."""
        self._sign_in_bar = QFrame()
        self._sign_in_bar.setObjectName("SignInBar")
        layout = QHBoxLayout(self._sign_in_bar)
        layout.setContentsMargins(10, 4, 10, 4)
        label = QLabel("Sign in once to download the music")
        layout.addWidget(label, 1)
        self._sign_in_button = QPushButton("Sign in with Discord")
        self._sign_in_button.clicked.connect(self.request_sign_in.emit)
        layout.addWidget(self._sign_in_button)
        self._sign_in_bar.hide()
        return self._sign_in_bar

    def set_sign_in_needed(self, needed: bool) -> None:
        self._sign_in_bar.setVisible(needed)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 6, 0, 0)
        root.setSpacing(6)
        root.addWidget(self._build_sign_in_bar())
        root.addWidget(self._build_now_playing())
        root.addLayout(self._build_transport())
        root.addWidget(self._build_body(), 1)

    def _build_now_playing(self) -> QFrame:
        card = QFrame()
        card.setObjectName("NowPlayingCard")
        layout = QHBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(14)

        self._artwork = QLabel("no art")
        self._artwork.setObjectName("TrackArtwork")
        self._artwork.setFixedSize(ARTWORK_SIZE, ARTWORK_SIZE)
        self._artwork.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._artwork)

        info = QVBoxLayout()
        info.setSpacing(2)
        self._state_tag = QLabel("NOW PLAYING")
        self._state_tag.setObjectName("NowPlayingTag")
        info.addWidget(self._state_tag)
        self._title = QLabel("Waiting for music")
        self._title.setObjectName("TrackTitle")
        self._title.setMinimumWidth(240)
        info.addWidget(self._title)
        self._artist = QLabel("")
        self._artist.setObjectName("TrackArtist")
        info.addWidget(self._artist)

        progress_row = QHBoxLayout()
        self._progress = QSlider(Qt.Orientation.Horizontal)
        self._progress.setRange(0, 1000)
        self._progress.setEnabled(False)
        progress_row.addWidget(self._progress, 1)
        self._time = QLabel("0:00 / 0:00")
        self._time.setObjectName("PlayerMeta")
        progress_row.addWidget(self._time)
        info.addLayout(progress_row)
        layout.addLayout(info, 1)

        stats = QHBoxLayout()
        stats.setSpacing(22)
        self._stat_used = self._stat_block(stats, "TRACKS USED")
        self._stat_plays = self._stat_block(stats, "PLAYS")
        self._stat_eligible = self._stat_block(stats, "READY")
        for stat, text in (
            (self._stat_used, "Different tracks played in this stream, out of all tracks"),
            (self._stat_plays, "Tracks played in this stream, repeats included"),
            (self._stat_eligible, "Tracks that may play now. The others played not long ago."),
        ):
            stat.setToolTip(text)
        layout.addLayout(stats)

        session = QVBoxLayout()
        session.setSpacing(4)
        self._session_label = QLabel("STREAM SESSION")
        self._session_label.setObjectName("PlayerMeta")
        self._session_label.setAlignment(Qt.AlignmentFlag.AlignRight)
        session.addWidget(self._session_label)
        self._new_stream = QPushButton("New Stream")
        self._new_stream.setToolTip(
            "Press at the start of a stream: every track may play again. Votes stay."
        )
        self._new_stream.clicked.connect(self._new_stream_session)
        session.addWidget(self._new_stream)
        session.addStretch(1)
        layout.addLayout(session)
        return card

    def _stat_block(self, layout: QHBoxLayout, label: str) -> QLabel:
        box = QVBoxLayout()
        box.setSpacing(0)
        value = QLabel("0")
        value.setObjectName("StatValue")
        value.setAlignment(Qt.AlignmentFlag.AlignCenter)
        box.addWidget(value)
        caption = QLabel(label)
        caption.setObjectName("StatLabel")
        caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        box.addWidget(caption)
        layout.addLayout(box)
        return value

    def _build_transport(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(6)

        self._start_button = QPushButton("▶  Start Break")
        self._start_button.setObjectName("TransportPrimary")
        self._start_button.setMinimumWidth(130)
        self._start_button.setToolTip("Plays the library in random order until you end the break")
        self._start_button.clicked.connect(self.start_break)
        row.addWidget(self._start_button)

        self._pause_button = QPushButton("⏸  Pause")
        self._pause_button.clicked.connect(self.toggle_pause)
        row.addWidget(self._pause_button)

        self._next_button = QPushButton("⏭  Next Track")
        self._next_button.setToolTip(
            "Skips to a random track. Tracks with more votes come up more often."
        )
        self._next_button.clicked.connect(self.next_weighted)
        row.addWidget(self._next_button)

        self._stop_button = QPushButton("■  End Break (Fade)")
        self._stop_button.setObjectName("TransportStop")
        self._stop_button.setToolTip("Fades the music out and stops it")
        self._stop_button.clicked.connect(self.end_break)
        row.addWidget(self._stop_button)

        row.addSpacing(12)
        row.addWidget(QLabel("Volume"))
        self._volume = QSlider(Qt.Orientation.Horizontal)
        self._volume.setRange(0, 100)
        self._volume.setValue(self._settings.music.volume)
        self._volume.setFixedWidth(120)
        self._volume.valueChanged.connect(self._on_volume)
        row.addWidget(self._volume)

        row.addSpacing(12)
        row.addWidget(QLabel("Send music to"))
        self._device = QComboBox()
        self._device.setToolTip(
            "The sound device that OBS records. In OBS, add an Audio Output Capture and "
            "choose the same device."
        )
        self._device.setMinimumWidth(140)
        self._device.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self._device.setMinimumContentsLength(10)
        self._populate_devices()
        self._device.currentIndexChanged.connect(self._on_device_changed)
        row.addWidget(self._device)

        # One control for both directions. Off = you hear it too (and it still
        # reaches OBS through the device above); On = stream only, silent here.
        self._stream_only = QPushButton("🔊  Stream only: OFF")
        self._stream_only.setObjectName("StreamOnlyToggle")
        self._stream_only.setCheckable(True)
        self._stream_only.setMinimumWidth(150)
        self._stream_only.setToolTip(
            "ON: music goes only to the virtual device OBS captures — you hear "
            "nothing. OFF: it also plays through your default output while still "
            "reaching OBS. In OBS use Audio Output Capture on the device above."
        )
        self._stream_only.toggled.connect(self._on_stream_only_toggled)
        row.addWidget(self._stream_only)

        self._stream_hint = QPushButton("Get a virtual device ›")
        self._stream_hint.setObjectName("LinkButton")
        self._stream_hint.setToolTip(
            "Windows has no second audio output by default. Opens a short guide "
            "with a free option and a re-check."
        )
        self._stream_hint.setVisible(False)
        self._stream_hint.clicked.connect(self._show_stream_device_help)
        row.addWidget(self._stream_hint)
        row.addStretch(1)
        return row

    def _build_body(self) -> QSplitter:
        split = QSplitter(Qt.Orientation.Horizontal)

        library_card = QFrame()
        library_card.setObjectName("DetailPanel")
        library_layout = QVBoxLayout(library_card)
        library_layout.setContentsMargins(10, 8, 10, 10)
        library_layout.setSpacing(6)

        head = QHBoxLayout()
        heading = QLabel("Library")
        heading.setObjectName("SectionTitle")
        head.addWidget(heading)
        self._library_summary = QLabel("")
        self._library_summary.setObjectName("Muted")
        head.addWidget(self._library_summary)
        how = QLabel("Double-click a track to play it")
        how.setObjectName("Muted")
        head.addWidget(how)
        head.addStretch(1)
        self._search = QLineEdit()
        self._search.setPlaceholderText("Search title, artist, album…")
        self._search.setFixedWidth(280)
        self._search.textChanged.connect(self._refresh_library)
        head.addWidget(self._search)
        library_layout.addLayout(head)

        self._library_stack = QStackedWidget()
        self._library_stack.addWidget(self._build_table())
        self._library_stack.addWidget(self._build_empty_state())
        library_layout.addWidget(self._library_stack, 1)
        split.addWidget(library_card)

        split.addWidget(self._build_sidebar())
        split.setSizes([1000, 330])
        return split

    def _build_table(self) -> QTableWidget:
        self._table = QTableWidget(0, 5)
        self._table.setHorizontalHeaderLabels(["Title", "Artist", "Album", "Votes", "Status"])
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.verticalHeader().setVisible(False)
        for column, text in (
            (3, "Tracks with more votes come up more often"),
            (4, "When the track may come up again by itself.\nYou can always play it by hand."),
        ):
            self._table.horizontalHeaderItem(column).setToolTip(text)
        header = self._table.horizontalHeader()
        for column in (0, 1, 2):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
            item = self._table.horizontalHeaderItem(column)
            if item is not None:
                item.setTextAlignment(
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
                )
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self._table.cellDoubleClicked.connect(self._play_selected_row)
        return self._table

    def _build_empty_state(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 24, 16, 24)
        layout.setSpacing(8)
        layout.addStretch(1)

        title = QLabel("The music is not on this PC yet")
        title.setObjectName("SectionTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)

        self._empty_detail = QLabel(
            "Sign in, and LCA downloads it by itself. That can take a few minutes. "
            "After that it also works without signing in."
        )
        self._empty_detail.setObjectName("Muted")
        self._empty_detail.setWordWrap(True)
        self._empty_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._empty_detail)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        download = QPushButton("Download music…")
        download.clicked.connect(self.request_media_download.emit)
        buttons.addWidget(download)
        open_folder = QPushButton("Open media folder")
        open_folder.clicked.connect(self._open_media_folder)
        buttons.addWidget(open_folder)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addStretch(1)
        return page

    def _build_sidebar(self) -> QWidget:
        side = QWidget()
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(6)

        one_tap = QFrame()
        one_tap.setObjectName("SideCard")
        one_tap_layout = QVBoxLayout(one_tap)
        one_tap_layout.setContentsMargins(10, 8, 10, 10)
        one_tap_layout.setSpacing(6)
        heading = QLabel("One-tap tracks")
        heading.setObjectName("SectionTitle")
        heading.setToolTip("For special moments: one press plays it right away")
        one_tap_layout.addWidget(heading)
        for label, group in (
            ("♫  Silver Scrapes", "silver_scrapes"),
            ("♫  Echoes from the Archives", "echoes"),
            ("♫  Random Worlds Orchestral", "worlds_orchestral"),
        ):
            button = QPushButton(label)
            button.clicked.connect(lambda _=False, name=group: self.play_group(name))
            one_tap_layout.addWidget(button)
        side_layout.addWidget(one_tap)

        history = QFrame()
        history.setObjectName("SideCard")
        history_layout = QVBoxLayout(history)
        history_layout.setContentsMargins(10, 8, 10, 10)
        history_layout.setSpacing(4)
        history_heading = QLabel("Recently played")
        history_heading.setObjectName("SectionTitle")
        history_layout.addWidget(history_heading)
        self._history_layout = QVBoxLayout()
        self._history_layout.setSpacing(2)
        history_layout.addLayout(self._history_layout)
        history_layout.addStretch(1)
        side_layout.addWidget(history, 1)
        return side

    # ── engine wiring ──────────────────────────────────────────────────────
    def _connect_engine(self) -> None:
        self._engine.position_changed.connect(self._on_position)
        self._engine.duration_changed.connect(self._on_duration)
        self._engine.state_changed.connect(self._on_state)
        self._engine.track_finished.connect(self._on_track_finished)
        self._engine.fade_finished.connect(self._on_fade_finished)
        self._engine.error_occurred.connect(self._on_error)

        # Devices can appear while the app is open (driver installed, headset
        # plugged in), so re-enumerate and re-check the stream-only setup.
        # audioOutputsChanged is an instance signal in PySide6.
        self._media_devices = QMediaDevices(self)
        self._media_devices.audioOutputsChanged.connect(self._on_outputs_changed)
        self._engine.set_fade(
            self._settings.music.fade_enabled, self._settings.music.fade_ms
        )
        self._engine.set_volume_curve(self._settings.music.volume_curve)
        self._engine.set_volume(self._settings.music.volume)

        if self._settings.music.stream_only:
            output_index = self._loopback_index()
            if output_index is not None:
                self._device.setCurrentIndex(output_index)
        self._sync_stream_only_controls()
        self._apply_routing()

    def _populate_devices(self) -> None:
        self._device.blockSignals(True)
        self._device.clear()
        outputs = PlaybackEngine.audio_outputs()
        for device in outputs:
            loopback = devices.is_loopback_description(device.description())
            self._device.addItem(
                devices.device_label(device.description(), loopback),
                devices.device_id(device),
            )
        wanted = self._settings.music.stream_device_id
        index = 0
        default_id = devices.device_id(PlaybackEngine.default_output())
        for position in range(self._device.count()):
            if wanted and self._device.itemData(position) == wanted:
                index = position
                break
            if not wanted and self._device.itemData(position) == default_id:
                index = position
        if self._device.count():
            self._device.setCurrentIndex(index)
            self._engine.set_output_device(PlaybackEngine.audio_outputs()[index])
        self._device.blockSignals(False)

    def _loopback_index(self) -> int | None:
        outputs = PlaybackEngine.audio_outputs()
        return devices.pick_loopback_index([device.description() for device in outputs])

    def _has_loopback_device(self) -> bool:
        return self._loopback_index() is not None

    def _update_stream_hint(self) -> None:
        """Show the 'get a virtual device' link while no such device exists."""
        self._stream_hint.setVisible(not self._has_loopback_device())

    def _rescan_devices(self) -> int:
        """Re-enumerate outputs (used by the guidance dialog's Re-check)."""
        self._populate_devices()
        self._update_stream_hint()
        outputs = PlaybackEngine.audio_outputs()
        return len(
            [d for d in outputs if devices.is_loopback_description(d.description())]
        )

    def _show_stream_device_help(self) -> None:
        from league_cast_assist.ui.stream_device_dialog import StreamDeviceHelpDialog

        dialog = StreamDeviceHelpDialog(self.window(), refresh=self._rescan_devices)
        dialog.exec()
        if dialog.device_found and not self._stream_only.isChecked():
            self._stream_only.setChecked(True)

    def _on_outputs_changed(self) -> None:
        """A device was plugged in, installed or removed while the app is open."""
        self._populate_devices()
        self._update_stream_hint()
        if self._settings.music.stream_only and not self._selected_is_loopback():
            output_index = self._loopback_index()
            if output_index is not None:
                self._device.setCurrentIndex(output_index)

    def _selected_is_loopback(self) -> bool:
        outputs = PlaybackEngine.audio_outputs()
        index = self._device.currentIndex()
        if index < 0 or index >= len(outputs):
            return False
        return devices.is_loopback_description(outputs[index].description())

    def _sync_stream_only_controls(self) -> None:
        """Reflect the persisted routing switch and the device hint."""
        stream_only = self._settings.music.stream_only
        self._stream_only.blockSignals(True)
        self._stream_only.setChecked(stream_only)
        self._stream_only.setText(
            "🔇  Stream only: ON" if stream_only else "🔊  Stream only: OFF"
        )
        self._stream_only.blockSignals(False)
        self._update_stream_hint()

    # ── public API used by the shell / strip ───────────────────────────────
    @property
    def current_song(self) -> Song | None:
        return self._current

    @property
    def is_playing(self) -> bool:
        return self._engine.state == "playing"

    @property
    def playback_state(self) -> str:
        return self._engine.state

    def start_break(self) -> None:
        if self._engine.state == "playing":
            self.status_message.emit("Break already active.")
            return
        self.next_weighted()

    def next_weighted(self) -> None:
        here = [song for song in self._library.songs.values() if self._on_this_pc(song)]
        if not here:
            self.status_message.emit("The music is not on this PC yet. Press Download music.")
            return
        song = selection.pick_weighted(
            here,
            self._library.play_history(),
            self._library.votes_by_song(),
            self._pending_song_id,
        )
        if song is None:
            self.status_message.emit(
                "No eligible tracks yet — five other songs are required between repeats."
            )
            return
        self.play_song(song)

    def _on_this_pc(self, song: Song) -> bool:
        path = resolve_media(self._media_root, song.file_path)
        return path is not None and path.is_file()

    def toggle_pause(self) -> None:
        self._engine.toggle_pause()

    def end_break(self) -> None:
        if self._engine.state == "stopped":
            self._clear_now_playing()
            return
        self._engine.stop(fade=True)

    def play_group(self, group_name: str) -> None:
        songs = selection.group_songs(self._library.songs.values(), group_name)
        if not songs:
            self.status_message.emit(f"No tracks configured for {group_name}.")
            return
        if group_name == "worlds_orchestral":
            self.play_song(random.choice(songs))
        else:
            self.play_song(songs[0])

    def play_song(self, song: Song) -> None:
        if song.playback_mode == "disabled":
            self.status_message.emit(f"{song.title} is disabled.")
            return
        path = resolve_media(self._media_root, song.file_path)
        if path is None or not path.is_file():
            self.status_message.emit(f"Missing audio file: {song.file_path}")
            return
        self._current = song
        self._pending_song_id = song.song_id
        self._engine.play_path(path)
        self._show_now_playing(song)
        self.status_message.emit(f"Loading: {song.title}")
        self.track_changed.emit(song)

    def refresh_all(self) -> None:
        self._refresh_library()
        self._refresh_stats()
        self._refresh_history()
        self._refresh_session_label()

    def set_media_root(self, root: Path) -> None:
        self._media_root = root
        if self._current is not None:
            self._load_artwork(self._current)
        self._refresh_library()

    def apply_settings(self, settings: AppSettings) -> None:
        """Take over the settings that the dialog made, and what they say about the sound."""
        self._settings = settings
        volume = self._settings.music.volume
        self._volume.blockSignals(True)
        self._volume.setValue(volume)
        self._volume.blockSignals(False)
        self._engine.set_fade(
            self._settings.music.fade_enabled, self._settings.music.fade_ms
        )
        self._engine.set_volume_curve(self._settings.music.volume_curve)
        self._engine.set_volume(volume)

        if self._settings.music.stream_only:
            output_index = self._loopback_index()
            if output_index is not None and output_index != self._device.currentIndex():
                self._device.setCurrentIndex(output_index)
        self._sync_stream_only_controls()
        self._apply_routing()

    # ── library / stats ────────────────────────────────────────────────────
    def _refresh_library(self) -> None:
        term = self._search.text().casefold() if hasattr(self, "_search") else ""
        history = self._library.play_history()
        votes = self._library.votes_by_song()
        songs = sorted(self._library.songs.values(), key=lambda song: song.title.casefold())
        rows = [song for song in songs if term in song.search_text] if term else songs

        self._rows = rows
        self._table.setRowCount(len(rows))
        for index, song in enumerate(rows):
            values = (
                song.title,
                song.artist,
                song.album or "",
                str(votes.get(song.song_id, 0)),
                selection.status_text(song, history),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setData(Qt.ItemDataRole.UserRole, song.song_id)
                self._table.setItem(index, column, item)

        # The list comes with LCA, the music does not: without a file nothing can play.
        has_library = self._library.available and any(
            map(self._on_this_pc, self._library.songs.values())
        )
        self._library_stack.setCurrentIndex(0 if has_library else 1)
        if not self._library.available:
            self._empty_detail.setText(
                f"Music library could not be opened.\n{self._library.error}\n\n"
                f"Expected at: {self._library.db_path}"
            )
        count = len(self._library.songs)
        size_mb = self._media_size_mb()
        self._library_summary.setText(
            f"{count} tracks · {size_mb:,.0f} MB" if has_library else "not on this PC yet"
        )

    def _media_size_mb(self) -> float:
        music_dir = self._media_root / "music"
        if not music_dir.is_dir():
            return 0.0
        total = 0
        for path in music_dir.glob("*"):
            if path.is_file():
                try:
                    total += path.stat().st_size
                except OSError:
                    continue
        return total / 1_000_000

    def _refresh_stats(self) -> None:
        stats = self._library.stats()
        self._stat_used.setText(f"{stats.used}/{stats.total}" if stats.total else "0/0")
        self._stat_plays.setText(str(stats.plays))
        self._stat_eligible.setText(str(stats.eligible))

    def _refresh_history(self) -> None:
        while self._history_layout.count():
            item = self._history_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())

        history = self._library.play_history()
        recent: list[tuple[int, int]] = []  # (song_id, repeats)
        for song_id in history:
            if recent and recent[-1][0] == song_id:
                recent[-1] = (song_id, recent[-1][1] + 1)
            else:
                recent.append((song_id, 1))
        recent = recent[-5:][::-1]
        if not recent:
            empty = QLabel("Nothing played yet in this session.")
            empty.setObjectName("PlayerMeta")
            self._history_layout.addWidget(empty)
            return
        for position, (song_id, repeats) in enumerate(recent):
            song = self._library.song(song_id)
            name = song.title if song else f"#{song_id}"
            suffix = f"  ×{repeats}" if repeats > 1 else ""
            label = QLabel(f"{position + 1}. {name}{suffix}")
            label.setWordWrap(True)
            self._history_layout.addWidget(label)

    def _clear_layout(self, layout) -> None:  # noqa: ANN001
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _refresh_session_label(self) -> None:
        session = self._library.session_id
        self._session_label.setText(f"STREAM SESSION #{session}" if session else "NO SESSION")

    # ── now playing ────────────────────────────────────────────────────────
    def _show_now_playing(self, song: Song) -> None:
        self._title.setText(song.title)
        subtitle = song.artist
        if song.album:
            subtitle = f"{song.artist} — {song.album}" if song.artist else song.album
        self._artist.setText(subtitle)
        self._load_artwork(song)
        self._progress.setValue(0)
        self._time.setText(f"0:00 / {clock(int(song.duration_seconds * 1000))}")

    def _load_artwork(self, song: Song) -> None:
        pixmap = QPixmap()
        path = resolve_media(self._media_root, song.artwork_path)
        if path is not None and path.is_file():
            pixmap = QPixmap(str(path))
        if pixmap.isNull():
            self._artwork.setPixmap(QPixmap())
            self._artwork.setText("no art")
            return
        self._artwork.setText("")
        self._artwork.setPixmap(
            pixmap.scaled(
                ARTWORK_SIZE,
                ARTWORK_SIZE,
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    def _clear_now_playing(self) -> None:
        self._current = None
        self._pending_song_id = None
        self._title.setText("Waiting for music")
        self._artist.clear()
        self._artwork.setPixmap(QPixmap())
        self._artwork.setText("no art")
        self._progress.setValue(0)
        self._time.setText("0:00 / 0:00")
        self._state_tag.setText("NOW PLAYING")
        self.track_changed.emit(None)

    # ── engine slots ───────────────────────────────────────────────────────
    def _on_position(self, position: int, duration: int) -> None:
        self._progress.setValue(int(1000 * position / duration) if duration > 0 else 0)
        self._time.setText(f"{clock(position)} / {clock(duration)}")

    def _on_duration(self, duration: int) -> None:
        self._time.setText(f"{clock(self._engine.position)} / {clock(duration)}")

    def _on_state(self, state: str) -> None:
        if state == "playing":
            self._state_tag.setText("NOW PLAYING")
            self._pause_button.setText("⏸  Pause")
            if self._pending_song_id is not None:
                self._library.record_play(self._pending_song_id)
                self._pending_song_id = None
                self._refresh_library()
                self._refresh_stats()
                self._refresh_history()
            self.status_message.emit(
                f"Playing: {self._current.title}" if self._current else "Playing"
            )
        elif state == "paused":
            self._state_tag.setText("PAUSED")
            self._pause_button.setText("▶  Resume")
        elif state == "fading":
            self._state_tag.setText("FADING OUT")
        else:
            self._pause_button.setText("⏸  Pause")

    def _on_track_finished(self) -> None:
        current = self._current
        if current is not None and selection.continues_after_manual(
            current.playback_mode, self._settings.music.autoplay_after_manual
        ):
            self.status_message.emit("Special track finished — continuing with the shuffle.")
            self.next_weighted()
            return
        if current is not None and current.playback_mode == "manual":
            self._clear_now_playing()
            self.status_message.emit("Special track finished.")
            return
        self.next_weighted()

    def _on_fade_finished(self) -> None:
        self._clear_now_playing()
        self.status_message.emit("Break ended.")

    def _on_error(self, description: str) -> None:
        self._pending_song_id = None
        self._clear_now_playing()
        self.status_message.emit(f"Playback error: {description}")

    # ── user actions ───────────────────────────────────────────────────────
    def _play_selected_row(self, row: int, _column: int) -> None:
        if 0 <= row < len(self._rows):
            self.play_song(self._rows[row])

    def _on_volume(self, value: int) -> None:
        self._engine.set_volume(value)
        self._settings.music.volume = int(value)
        self.settings_changed.emit()

    def _on_device_changed(self, index: int) -> None:
        outputs = PlaybackEngine.audio_outputs()
        if index < 0 or index >= len(outputs):
            return
        self._engine.set_output_device(outputs[index])
        self._settings.music.stream_device_id = devices.device_id(outputs[index])

        # A physical output cannot be heard by the producer and captured by OBS
        # separately, so the stream-only promise no longer holds.
        if self._settings.music.stream_only and not self._selected_is_loopback():
            self._settings.music.stream_only = False
            self._sync_stream_only_controls()
            self.status_message.emit(
                "That output goes to your speakers, so 'Send to stream only' was "
                "turned off. Pick a virtual device (marked · virtual) for it."
            )

        self._apply_routing()
        self.settings_changed.emit()

    def _on_stream_only_toggled(self, enabled: bool) -> None:
        if enabled:
            output_index = self._loopback_index()
            if output_index is None:
                self._settings.music.stream_only = False
                self._sync_stream_only_controls()
                self.status_message.emit("No virtual audio device to send music to yet.")
                self._show_stream_device_help()
                return
            self._settings.music.stream_only = True
            self._device.setCurrentIndex(output_index)  # routes audio + persists the device
            self._sync_stream_only_controls()
            output = PlaybackEngine.audio_outputs()
            name = (
                output[self._device.currentIndex()].description()
                if 0 <= self._device.currentIndex() < len(output)
                else "the virtual device"
            )
            self.status_message.emit(
                f"Music goes to {name} only — you won't hear it. In OBS, capture "
                "that device with Audio Output Capture."
            )
        else:
            self._settings.music.stream_only = False
            self._sync_stream_only_controls()
            if self._selected_is_loopback():
                self.status_message.emit(
                    "Music also plays on your speakers while it goes to OBS."
                )
            else:
                self.status_message.emit(
                    "Music plays on your selected output. Pick a virtual device "
                    "(marked · virtual) to send it to OBS instead."
                )
        self._apply_routing()
        self.settings_changed.emit()

    def _apply_routing(self) -> None:
        """Single source of truth: output device + stream-only decide monitoring."""
        wanted = devices.should_monitor(
            self._settings.music.stream_only, self._selected_is_loopback()
        )
        applied = self._engine.set_monitor_enabled(wanted)
        self._settings.music.monitor_enabled = applied
        if wanted and not applied:
            self.status_message.emit(
                "Your default output is that same device, so music can only be "
                "heard once. Pick a different default output to hear it locally."
            )

    def _new_stream_session(self) -> None:
        result = QMessageBox.question(
            self,
            "New stream session",
            "Start a new stream? This resets the play history and repeat "
            "cooldowns, but keeps all votes.",
        )
        if result != QMessageBox.StandardButton.Yes:
            return
        self.end_break()
        self._library.new_stream_session()
        self.refresh_all()
        self.status_message.emit(f"Started stream session #{self._library.session_id}")

    def _open_media_folder(self) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        folder = self._media_root
        if not folder.exists():
            self.status_message.emit(f"Media folder not found: {folder}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
