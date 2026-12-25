"""Moves this PC's spectator game to the moment the producer's game shows. No Qt.

League has a playback control for spectator games and replays. It is off until
``EnableReplayApi=1`` is in the game's settings file, which the game reads when it starts.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import psutil

from league_cast_assist.data.client_discovery import ClientDiscovery
from league_cast_assist.data.live_client import ON_THIS_PC

LOGGER = logging.getLogger(__name__)

BASE_URL = "https://127.0.0.1:2999"
CLOSE_ENOUGH = 0.3  # seconds
JUMP_FROM = 2.0  # below this, the game runs faster or slower for a moment instead
TRIM = 0.5  # how much faster or slower
SEEK_TIMEOUT = 45.0  # going back far makes the game replay everything until there
SWITCHED_ON = (
    "League needed a setting for this, and LCA has just switched it on. "
    "Close your spectator game, open it again, and press the button once more."
)
NOT_ALLOWED = (
    "League needs a setting for this. Tick “Keep League's playback control switched on” "
    "in Settings → Interface, then open your spectator game again."
)


class SyncError(Exception):
    """Its text is shown to the caster."""


class PlaybackSync:
    def __init__(
        self,
        producer_clock: Callable[[], float | None],
        *,
        base_url: str = BASE_URL,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        allowed: bool = True,
        switch_on: Callable[[], bool] | None = None,
    ) -> None:
        self._producer_clock = producer_clock
        self._base_url = base_url
        self._transport = transport
        self._clock = clock
        self._sleep = sleep
        self._allowed = allowed  # to change League's setting
        self._switch_on = switch_on or switch_playback_control_on

    def run(self, shared: dict[str, Any], producer_paused: bool = False) -> str:
        """Do it, and return what to tell the caster."""
        options: dict[str, Any] = dict(ON_THIS_PC)
        if self._transport is not None:
            options["transport"] = self._transport
        with httpx.Client(base_url=self._base_url, timeout=10.0, **options) as http:
            self._same_game(http, shared)
            try:
                return self._sync(http, producer_paused)
            except httpx.HTTPError as error:
                LOGGER.warning("Clock sync failed: %s", error.__class__.__name__)
                raise SyncError("Your game did not answer. Try it once more.") from None

    # ── steps ──────────────────────────────────────────────────────────────
    def _same_game(self, http: httpx.Client, shared: dict[str, Any]) -> None:
        try:
            mine = http.get("/liveclientdata/allgamedata").raise_for_status().json()
        except (httpx.HTTPError, ValueError):
            raise SyncError("Open the match in your League client first.") from None
        me = mine.get("activePlayer")
        if isinstance(me, dict) and me and "error" not in me:
            raise SyncError("You are playing in this match, so there is nothing to sync.")
        ours, theirs = lineup(mine), lineup(shared)
        if ours and theirs and 2 * len(ours & theirs) < min(len(ours), len(theirs)):
            raise SyncError("Your game is a different match than the producer's.")

    def _get_playback(self, http: httpx.Client) -> dict[str, Any]:
        response = http.get("/replay/playback")
        if response.status_code == 404:
            if not self._allowed:
                raise SyncError(NOT_ALLOWED)
            if not self._switch_on():
                raise SyncError(
                    "League's playback control is off, and LCA could not switch it on. "
                    "Open League once, then press the button again."
                )
            raise SyncError(SWITCHED_ON)
        return response.raise_for_status().json()

    def _set(self, http: httpx.Client, **values: Any) -> None:
        http.post("/replay/playback", json=values).raise_for_status()

    def _behind(self, http: httpx.Client) -> tuple[float, dict[str, Any]]:
        """How many seconds this game is behind the producer's, and its state."""
        asked = self._clock()
        playback = self._get_playback(http)
        answered = self._clock()
        target = self._producer_clock()
        if target is None:
            raise SyncError("There is nothing new from your producer. Try it once more later.")
        mine = float(playback["time"])
        if not playback.get("paused"):
            mine += (answered - asked) / 2
        return target - mine, playback

    def _sync(self, http: httpx.Client, producer_paused: bool) -> str:
        behind, playback = self._behind(http)
        if playback.get("paused") and not producer_paused:
            self._set(http, paused=False)
        if playback.get("speed", 1.0) != 1.0:
            self._set(http, speed=1.0)

        lead = 0.0  # the game goes on while it jumps
        for _ in range(3):
            if abs(behind) <= JUMP_FROM:
                break
            # A live match has only been seen until ``length``.
            goal = max(0.0, float(playback["time"]) + behind + lead)
            head = float(playback.get("length") or 0.0)
            at_the_end = bool(head) and goal > head - 0.5
            self._set(http, time=max(0.0, head - 0.5) if at_the_end else goal)
            self._wait_for_seek(http)
            behind, playback = self._behind(http)
            if at_the_end and behind > JUMP_FROM:
                return (
                    f"As close as your game can get: {behind:.0f} s behind the producer. "
                    "It has not received more of the match yet."
                )
            lead += behind

        if CLOSE_ENOUGH < abs(behind) <= JUMP_FROM and not producer_paused:
            try:
                self._set(http, speed=1.0 + TRIM if behind > 0 else 1.0 - TRIM)
                self._sleep(abs(behind) / TRIM)
            finally:
                self._set(http, speed=1.0)
            behind, playback = self._behind(http)

        if abs(behind) > JUMP_FROM:
            raise SyncError(
                f"Your game is still {abs(behind):.0f} s off. Press the button once more."
            )
        if producer_paused:
            return "Your game is at the producer's moment. Theirs is paused; pause yours too."
        return "Your game now runs in step with the producer's."

    def _wait_for_seek(self, http: httpx.Client) -> None:
        until = self._clock() + SEEK_TIMEOUT
        self._sleep(0.5)
        while self._clock() < until:
            try:
                if not self._get_playback(http).get("seeking"):
                    return
            except httpx.TimeoutException:
                pass  # it is busy catching up
            self._sleep(0.25)
        raise SyncError("Your game takes too long to jump. Wait a moment, then try again.")


def lineup(payload: dict[str, Any]) -> set[tuple[str, str]]:
    players = payload.get("allPlayers")
    return {
        (str(p.get("team")), str(p.get("rawChampionName") or p.get("championName")))
        for p in (players if isinstance(players, list) else [])
        if isinstance(p, dict)
    }


# ── the setting ────────────────────────────────────────────────────────────
RIOTS_RECORD = Path(
    "C:/ProgramData/Riot Games/Metadata/league_of_legends.live/"
    "league_of_legends.live.product_settings.yaml"
)


def recorded_league_folder(record: Path | None = None) -> Path | None:
    """Where Riot's installer put League, on whichever drive. League need not run."""
    try:
        text = (record or RIOTS_RECORD).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = re.search(r"""^\s*product_install_full_path:\s*["']?([^"'\r\n]+)""", text, re.M)
    return Path(found.group(1).strip()) if found else None


def game_settings_file() -> Path | None:
    """``Config/game.cfg`` of the League on this PC."""
    folders: list[Path] = []
    for process in psutil.process_iter(["name"]):
        try:
            if (process.info.get("name") or "").lower() == "league of legends.exe":
                folders.append(Path(process.exe()).parent.parent)
        except (psutil.Error, OSError):
            continue
    recorded = recorded_league_folder()
    if recorded is not None:
        folders.append(recorded)
    if (path := _settings_in(folders)) is not None:
        return path
    lockfile = ClientDiscovery().find_lockfile()  # can take seconds
    folders = [lockfile.parent] if lockfile is not None else []
    folders += [path.parent for path in ClientDiscovery.DEFAULT_LOCKFILE_LOCATIONS]
    return _settings_in(folders)


def _settings_in(folders: list[Path]) -> Path | None:
    paths = (folder / "Config" / "game.cfg" for folder in folders)
    return next((path for path in paths if path.is_file()), None)


def describe_playback_control() -> str:
    """For Settings: whether it is on, and in which League."""
    recorded = recorded_league_folder()  # first, as it is quick
    path = _settings_in([recorded] if recorded else []) or game_settings_file()
    if path is None:
        return "LCA did not find League on this PC. It looks again at every start."
    try:
        text = path.read_bytes().decode("latin-1")
    except OSError:
        return f"LCA cannot read League's settings in {path.parent.parent}."
    state = "on" if with_playback_control(text) == text else "off"
    return f"Now {state} in {path.parent.parent}."


def with_playback_control(text: str) -> str:
    """The settings with the control on; everything else stays as it is."""
    end = "\r\n" if "\r\n" in text else "\n"
    # [^\S\r\n]: spaces, but not the end of the line.
    line = re.compile(r"^[^\S\r\n]*EnableReplayApi[^\S\r\n]*=[^\r\n]*", re.I | re.M)
    if line.search(text):
        return line.sub("EnableReplayApi=1", text)
    section = re.search(r"^[^\S\r\n]*\[General\][^\r\n]*(\r?\n|\Z)", text, re.I | re.M)
    if section is None:
        return f"[General]{end}EnableReplayApi=1{end}{text}"
    head = text[: section.end()]
    if not head.endswith("\n"):
        head += end
    return f"{head}EnableReplayApi=1{end}{text[section.end():]}"


def switch_playback_control_on(path: Path | None = None) -> bool:
    """True once the setting is in the file. The game sees it at its next start."""
    path = path or game_settings_file()
    if path is None:
        LOGGER.warning("Could not find League to switch its playback control on")
        return False
    try:
        before = path.read_bytes().decode("latin-1")  # any byte comes back as it was
        after = with_playback_control(before)
        if after != before:
            new = path.with_name(path.name + ".lca")
            new.write_bytes(after.encode("latin-1"))
            os.replace(new, path)
            LOGGER.info("Switched League's playback control on")
    except OSError as error:
        LOGGER.warning("Could not change League's settings: %s", error.__class__.__name__)
        return False
    return True
