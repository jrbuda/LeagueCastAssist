from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator

APP_NAME = "LeagueCastAssist"
APP_AUTHOR = "LeagueCastAssist"
LOGGER = logging.getLogger(__name__)


class AssetSettings(BaseModel):
    mode: Literal["local", "remote"] = "local"
    source: Literal["communitydragon", "datadragon"] = "communitydragon"
    version: str = "latest"


class PollingSettings(BaseModel):
    live_client_seconds: float = Field(default=2.0, gt=0)
    lcu_seconds: float = Field(default=3.0, gt=0)
    item_value_sample_seconds: float = Field(default=5.0, gt=0)


class UiSettings(BaseModel):
    theme: Literal["dark"] = "dark"
    hover_to_describe: bool = False
    # Who uses this install: picks which tabs show. None until asked.
    role: Literal["caster", "producer", "both"] | None = None


class UpdateSettings(BaseModel):
    auto_check: bool = True


class MusicSettings(BaseModel):
    volume: int = Field(default=80, ge=0, le=100)
    # How slider position maps to amplitude. "linear" is the old behaviour and
    # stays selectable so the curve can be chosen by ear during QA.
    volume_curve: Literal["linear", "squared", "db40", "db60"] = "db40"
    fade_enabled: bool = True
    fade_ms: int = Field(default=200, ge=40, le=1000)
    autoplay_after_manual: bool = True
    monitor_enabled: bool = False
    stream_device_id: str = ""
    stream_only: bool = False
    overlay_enabled: bool = True
    in_match_strip: bool = True
    media_dir: str = ""
    detached: bool = False
    detached_geometry: list[int] | None = None
    auto_start_on_game_end: bool = False
    auto_start_delay_seconds: float = Field(default=60.0, ge=0, le=600)


class FocusSettings(BaseModel):
    show_music_when_idle: bool = True
    raise_music_when_idle: bool = True
    show_match_in_game: bool = True
    raise_match_in_game: bool = True
    idle_return_delay_seconds: float = Field(default=8.0, ge=0, le=120)


class CatalogSettings(BaseModel):
    """Media server (lca.budaslounge.com). Empty ``base_url`` keeps it inert."""

    base_url: str = "https://lca.budaslounge.com"
    manifest: str = "music/manifest.json"
    media_prefix: str = "media"
    # Music is fetched with the producer's hub access token (contract §11.4). An old
    # settings file's ``token`` field is ignored on load and dropped on the next save.
    sync_on_launch: bool = True
    # Legacy flag kept so older settings files load; superseded by sync_on_launch.
    auto_check: bool = False


class TelestratorSettings(BaseModel):
    """Shared drawing room. An empty ``relay_url`` means "run the relay here".

    ``room_code`` is chosen by whoever hosts the cast: the relay keeps one room
    per code, so two people who type the same code meet in the same room.
    """

    # Empty means "let the relay name me caster1, caster2, ...".
    caster_id: str = ""
    # Blank -> the app hosts a loopback relay on ``port``. Set this to join the
    # hosted relay instead (wss://lca.budaslounge.com/telestrator/ws).
    relay_url: str = "wss://lca.budaslounge.com/telestrator/ws"
    room_code: str = ""
    # Optional: whoever opens the room sets it, everyone else must match.
    room_password: str = ""
    # The code this LCA made: whoever made the room is its producer.
    own_room_code: str = ""
    share_match: bool = True
    # For casters: show the producer's match this much later.
    match_delay_seconds: int = Field(default=0, ge=0, le=120)
    # Legacy single-room key, migrated into room_code on load.
    room_key: str = ""
    # Public address used to build the OBS/overlay links; empty means loopback.
    public_url: str = "https://lca.budaslounge.com/telestrator"
    # Window the drawing overlay attaches to (case-insensitive title substring).
    attach_title: str = ""
    # Extra gap at the top of the drawing surface. 0 covers the whole window,
    # which is what the League client needs; Discord popouts add 40 automatically.
    top_inset: int = Field(default=0, ge=0, le=400)
    stream_aspect: float = Field(default=16 / 9, gt=0)
    overlay_enabled: bool = True
    # Name shown beside your room messages. Blank lets the relay number you
    # (producer1, producer2, ...). The drawing name on the caster tab is used
    # first when it is set.
    producer_name: str = ""
    # How incoming room messages announce themselves on this machine. Every
    # participant chooses their own: a producer on a second monitor may want the
    # detached window while a commentator in-game wants the corner popup.
    message_display: Literal["corner", "window", "both", "panel"] = "corner"
    message_popup_corner: Literal[
        "top-right", "top-left", "bottom-right", "bottom-left"
    ] = "top-right"
    message_popup_seconds: int = Field(default=8, ge=3, le=30)
    # WDA_EXCLUDEFROMCAPTURE on Windows: the popup is visible to the person at
    # the PC but absent from OBS/display capture. This is the privacy default.
    message_hide_from_capture: bool = True

    @model_validator(mode="after")
    def _migrate_room_key(self) -> TelestratorSettings:
        if not self.room_code and self.room_key:
            self.room_code = self.room_key
        self.room_key = ""
        return self


class HubSettings(BaseModel):
    """Integration hub sign-in. No token is ever stored here."""

    base_url: str = "https://lca.budaslounge.com/hub"
    # Finds the refresh token in Windows Credential Manager.
    user_id: str | None = None
    user_name: str | None = None
    # Discord server last chosen, for people with more than one. None: the hub's default.
    server: str | None = None


class ThreeViewSettings(BaseModel):
    """The three-lane view. The feed for OBS is served on this PC only, on ``port``."""

    port: int = Field(default=38070, ge=1024, le=65535)
    players: list[str] = Field(default_factory=list)  # the last friends list
    trim_seconds: float = Field(default=0.0, ge=-10, le=10)


class AppSettings(BaseModel):
    assets: AssetSettings = Field(default_factory=AssetSettings)
    polling: PollingSettings = Field(default_factory=PollingSettings)
    ui: UiSettings = Field(default_factory=UiSettings)
    updates: UpdateSettings = Field(default_factory=UpdateSettings)
    music: MusicSettings = Field(default_factory=MusicSettings)
    focus: FocusSettings = Field(default_factory=FocusSettings)
    catalog: CatalogSettings = Field(default_factory=CatalogSettings)
    telestrator: TelestratorSettings = Field(default_factory=TelestratorSettings)
    hub: HubSettings = Field(default_factory=HubSettings)
    threeview: ThreeViewSettings = Field(default_factory=ThreeViewSettings)
    first_launch_complete: bool = False
    # May LCA keep League's playback control switched on? None until asked.
    league_playback: bool | None = None
    last_seen_version: str = ""
    player_name_overrides: dict[str, str] = Field(default_factory=dict)
    team_name_overrides: dict[Literal["blue", "red"], str] = Field(default_factory=dict)


def config_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd()


def cache_dir() -> Path:
    return assets_dir()


def assets_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "assets"
    return Path.cwd() / "assets"


def media_dir() -> Path:
    """Default music/artwork root: ``assets/media`` beside the exe."""
    return assets_dir() / "media"


def music_db_path() -> Path:
    return config_dir() / "music.db"


def settings_path() -> Path:
    return config_dir() / "settings.json"


def can_save() -> bool:
    """Whether LCA may write where it stands. It may not in Program Files."""
    probe = config_dir() / ".lca-write-test"
    try:
        config_dir().mkdir(parents=True, exist_ok=True)
        probe.write_text("", encoding="utf-8")
        probe.unlink()
    except OSError:
        return False
    return True


def load_settings() -> AppSettings:
    path = settings_path()
    if not path.exists():
        return AppSettings()

    try:
        return AppSettings.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        LOGGER.warning("Failed to load settings, using defaults", exc_info=True)
        return AppSettings()


def save_settings(settings: AppSettings) -> None:
    path = settings_path()
    temp_path = path.with_suffix(f"{path.suffix}.tmp")
    try:
        config_dir().mkdir(parents=True, exist_ok=True)
        temp_path.write_text(
            json.dumps(settings.model_dump(mode="json"), indent=2),
            encoding="utf-8",
        )
        temp_path.replace(path)
    except OSError:
        LOGGER.warning("Failed to save settings", exc_info=True)
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
