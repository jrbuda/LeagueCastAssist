"""500x200 OBS capture surface, ported from the standalone music player.

The fixed size and window title are a contract with existing OBS scenes. The
old 15 s song / 5 s ``!upvote`` cycle is gone: the prompt used to appear in the
capture itself, which is not something casters want on their stream.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSlider, QVBoxLayout, QWidget

from league_cast_assist.music.models import Song
from league_cast_assist.music.paths import resolve_media

ART_SIZE = 180


def clock(ms: int) -> str:
    seconds = max(0, int(ms) // 1000)
    return f"{seconds // 60}:{seconds % 60:02d}"


class NowPlayingWindow(QWidget):
    """Fixed 500x200 content area intended for OBS Window Capture.

    OBS Window Capture binds to this window, so it has to stay alive for the
    whole app lifetime: it is shown from launch (idling on "Waiting for music")
    and cannot be closed or minimised by accident. Only ``allow_close()``
    followed by ``close()`` tears it down, which is what app shutdown does.
    """

    WINDOW_TITLE = "LeagueCastAssist — Now Playing (OBS)"

    def __init__(self, media_root: Path) -> None:
        super().__init__()
        self._media_root = media_root
        self._close_allowed = False
        self.setWindowTitle(self.WINDOW_TITLE)
        # Title bar only: no close/minimise buttons, so an OBS source cannot be
        # orphaned by a stray click.
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.CustomizeWindowHint
            | Qt.WindowType.WindowTitleHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(500, 200)
        self.setObjectName("nowPlaying")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        song_page = QWidget()
        song_page.setObjectName("songPage")
        layout = QHBoxLayout(song_page)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(14)

        self.art = QLabel("No artwork")
        self.art.setObjectName("TrackArtwork")
        self.art.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.art.setFixedSize(ART_SIZE, ART_SIZE)
        layout.addWidget(self.art)

        details = QVBoxLayout()
        details.setSpacing(5)
        heading = QLabel("NOW PLAYING")
        heading.setObjectName("NowPlayingTag")
        heading.setFixedHeight(16)
        details.addWidget(heading)

        self.title = QLabel("Waiting for music")
        self.title.setWordWrap(True)
        self.title.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.title.setFixedHeight(44)
        self.title.setObjectName("TrackTitle")
        details.addWidget(self.title)

        self.artist = QLabel("")
        self.artist.setWordWrap(True)
        self.artist.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.artist.setFixedHeight(30)
        self.artist.setObjectName("TrackArtist")
        details.addWidget(self.artist)

        details.addStretch()
        self.progress = QSlider(Qt.Orientation.Horizontal)
        self.progress.setEnabled(False)
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        details.addWidget(self.progress)

        self.time = QLabel("0:00 / 0:00")
        self.time.setObjectName("PlayerMeta")
        self.time.setAlignment(Qt.AlignmentFlag.AlignRight)
        details.addWidget(self.time)
        layout.addLayout(details, 1)
        outer.addWidget(song_page)

        self.setStyleSheet(
            """
            QWidget#nowPlaying { background: #111827; color: #eef2ff; }
            QWidget#songPage { background: #111827; }
            QLabel { color: #d4d9ee; font-size: 12px; }
            QLabel#NowPlayingTag { color: #a78bfa; font-size: 10px; font-weight: 700; }
            QLabel#TrackTitle { font-weight: bold; font-size: 16px; color: white; }
            QLabel#TrackArtist { color: #cbd5e1; }
            QSlider::groove:horizontal { background: #374151; height: 5px; }
            QSlider::sub-page:horizontal { background: #a78bfa; }
            QSlider::handle:horizontal { width: 0px; }
            QLabel#TrackArtwork { background: #0d1016; border: 1px solid #343d4c;
                                  border-radius: 6px; color: #5b6472; }
            """
        )

    def show_song(self, song: Song) -> None:
        self.title.setText(song.title)
        self.artist.setText(song.artist)

        pixmap = QPixmap()
        path = resolve_media(self._media_root, song.artwork_path)
        if path is not None and path.is_file():
            pixmap = QPixmap(str(path))
        if pixmap.isNull():
            self.art.setPixmap(QPixmap())
            self.art.setText("No artwork")
        else:
            self.art.setText("")
            self.art.setPixmap(
                pixmap.scaled(
                    ART_SIZE,
                    ART_SIZE,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )

    def update_progress(self, position: int, duration: int) -> None:
        self.progress.setValue(int(1000 * position / duration) if duration > 0 else 0)
        self.time.setText(f"{clock(position)} / {clock(duration)}")

    def clear_song(self) -> None:
        self.title.setText("Waiting for music")
        self.artist.clear()
        self.art.setPixmap(QPixmap())
        self.art.setText("No artwork")
        self.update_progress(0, 0)

    # ── lifecycle ──────────────────────────────────────────────────────────
    def allow_close(self) -> None:
        """Permit teardown; only app shutdown should call this."""
        self._close_allowed = True

    def closeEvent(self, event) -> None:  # noqa: ANN001, N802
        if self._close_allowed:
            super().closeEvent(event)
            return
        # Alt+F4 or a window-manager close: keep the OBS capture target alive.
        event.ignore()
        self.show()
