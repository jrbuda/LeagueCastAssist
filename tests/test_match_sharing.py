"""The producer's match in the casters' Match tab, and "Sync clock with producer"."""

from __future__ import annotations

import asyncio
import json
import socket
import time
from pathlib import Path

import httpx
import pytest

from league_cast_assist.config import AppSettings
from league_cast_assist.data import controller as controller_module
from league_cast_assist.data import playback_sync
from league_cast_assist.data.controller import AppController
from league_cast_assist.data.game_activity import is_in_game
from league_cast_assist.data.match_state import MatchStateReducer
from league_cast_assist.data.playback_sync import (
    PlaybackSync,
    SyncError,
    switch_playback_control_on,
    with_playback_control,
)
from league_cast_assist.data.room_match import RoomMatch
from league_cast_assist.hub.clock_sync import SpectatorClock
from league_cast_assist.models import MatchState
from league_cast_assist.telestrator.client import ControlLink
from league_cast_assist.telestrator.hub import TelestratorHub
from league_cast_assist.telestrator.protocol import clean_match
from league_cast_assist.telestrator.server import RelayServer


def match(seconds: float = 600.0, champion: str = "Ahri") -> dict:
    return {
        "activePlayer": {"error": "Spectator mode doesn't currently support this feature"},
        "allPlayers": [
            {
                "team": team,
                "championName": f"{champion}{index}",
                "riotId": f"Player{team}{index}#NA1",
                "level": 9,
                "items": [],
                "scores": {"kills": index, "deaths": 0, "assists": 0, "creepScore": 80},
            }
            for team in ("ORDER", "CHAOS")
            for index in range(5)
        ],
        "events": {"Events": [{"EventID": 0, "EventName": "GameStart", "EventTime": 0.0}]},
        "gameData": {"gameMode": "CLASSIC", "gameTime": seconds},
    }


def share(seconds: float = 600.0, lead: bool = True, **more: object) -> dict:
    return {"type": "match", "lead": lead, "age": 0.1, "data": match(seconds), **more}


class Socket:
    closed = False

    def __init__(self) -> None:
        self.got: list[dict] = []

    async def send_str(self, text: str) -> None:
        self.got.append(json.loads(text))


# ── what may come in ───────────────────────────────────────────────────────
def test_shared_text_cannot_carry_markup() -> None:
    dirty = match()
    dirty["allPlayers"][0]["riotId"] = '<img src="//evil/x">#NA1'
    cleaned = clean_match(dirty)
    assert cleaned is not None
    assert "<" not in json.dumps(cleaned)
    assert "activePlayer" not in cleaned


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {},
        {"gameData": {"gameTime": 1}, "allPlayers": "x"},
        {"gameData": {"gameTime": float("nan")}, "allPlayers": []},
        {"gameData": {"gameTime": True}, "allPlayers": []},
        {"gameData": {"gameTime": 1}, "allPlayers": [{}] * 21},
        {"gameData": {"gameTime": 1}, "allPlayers": [{"items": [0] * 30_000}]},
        {"gameData": {"gameTime": 1}, "allPlayers": [{"a": float("inf")}]},
    ],
)
def test_junk_is_not_a_match(bad: object) -> None:
    assert clean_match(bad) is None


def test_something_nested_very_deep_is_refused() -> None:
    deep: list = []
    for _ in range(500):
        deep = [deep]
    assert clean_match({"gameData": {"gameTime": 1}, "allPlayers": [deep]}) is None


# ── the room ───────────────────────────────────────────────────────────────
def test_the_room_passes_the_match_on_but_not_back(monkeypatch) -> None:
    room = TelestratorHub("friday")
    producer, caster = Socket(), Socket()
    room.attach_producer("prod", producer)
    room.attach_producer("cast", caster)
    asyncio.run(room.handle_match(share(), "prod"))
    assert producer.got == []
    assert caster.got[0]["from"] == "prod"
    assert caster.got[0]["data"]["gameData"]["gameTime"] == 600.0
    # Straight away again: dropped.
    asyncio.run(room.handle_match(share(601), "prod"))
    assert len(caster.got) == 1
    assert json.loads(room.match_payload())["age"] >= 0.1
    asyncio.run(room.handle_match({"data": None}, "prod"))
    assert caster.got[-1]["data"] is None
    assert room.match_payload() is None


def test_the_producer_goes_before_somebody_who_only_spectates_too() -> None:
    async def scenario() -> list[str]:
        room = TelestratorHub("friday")
        watcher = Socket()
        room.attach_producer("watcher", watcher)
        await room.handle_match(share(lead=False), "both")
        await room.handle_match(share(lead=False), "other")  # one at a time
        await room.handle_match(share(), "prod")  # the producer takes over
        await room.handle_match(share(lead=False), "both")
        await room.handle_match({"data": None}, "both")  # not theirs to end
        assert room.match is not None
        room.attach_producer("prod", Socket())
        room.detach_producer("prod", room.producers["prod"])
        await room.handle_match(share(lead=False), "both")  # free again at once
        return [message["from"] for message in watcher.got]

    assert asyncio.run(scenario()) == ["both", "prod", "both"]


def wait_for(check, seconds: float = 5.0) -> None:  # noqa: ANN001
    until = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < until, "took too long"
        time.sleep(0.02)


def test_a_match_travels_through_a_real_room() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = RelayServer(port=port)
    server.start()
    url = f"ws://127.0.0.1:{port}/ws"
    seen, late = RoomMatch(), RoomMatch()
    links = [
        ControlLink(url, room="friday", display_name="prod"),
        ControlLink(url, room="friday", display_name="cast", on_match=seen.put),
        ControlLink(url, room="friday", display_name="late", on_match=late.put),
    ]
    try:
        links[0].start()
        links[1].start()
        wait_for(lambda: links[0].shares_match and links[1].shares_match)
        assert links[0].send_match(share())
        wait_for(lambda: seen.newest is not None)
        assert seen.newest.sender == "prod" and seen.newest.lead
        links[2].start()  # joins later, and still sees it
        wait_for(lambda: late.newest is not None)
        assert abs(late.clock_now() - seen.clock_now()) < 0.3
        links[0].send_match({"data": None})
        wait_for(lambda: seen.newest is None)
    finally:
        for link in links:
            link.stop()
        server.stop()


# ── the producer's clock ───────────────────────────────────────────────────
def test_the_clock_runs_on_between_two_shares_and_stops_in_a_pause() -> None:
    now = [100.0]
    room = RoomMatch(lambda: now[0])
    room.put(share(600))
    now[0] = 102.0
    assert room.clock_now() == pytest.approx(602.1)
    room.put(share(600))
    assert room.paused
    now[0] = 103.0
    assert room.clock_now() == 600
    now[0] = 130.0
    assert room.clock_now() is None and room.newest is not None
    now[0] = 200.0
    assert room.newest is None


def test_the_same_share_twice_is_not_a_pause() -> None:
    now = [100.0]
    room = RoomMatch(lambda: now[0])
    room.put(share(600))
    room.put(share(600))
    assert not room.paused


def test_a_delay_shows_an_older_share() -> None:
    now = [100.0]
    room = RoomMatch(lambda: now[0])
    room.delay = 5.0
    room.put(share(600))
    assert room.to_show() is None
    now[0] = 104.0
    room.put(share(604))
    now[0] = 105.5
    assert room.to_show().game_time == 600
    assert room.clock_shown() == pytest.approx(600.6)  # the share was 0.1 s old
    assert room.clock_now() == pytest.approx(605.6)
    now[0] = 108.0
    room.put(share(604))  # paused
    now[0] = 111.0
    assert room.clock_shown() == 604


def test_the_idle_client_is_not_called_none() -> None:
    state = MatchStateReducer(None, None, None)
    assert state.apply_lcu_phase("None").status == "League client connected"
    assert state.apply_lcu_phase("Lobby").status == "League client connected: Lobby"


# ── the Match tab ──────────────────────────────────────────────────────────
class Game:
    """The caster's own game; ``None`` is no game."""

    data: dict | None = None

    async def all_game_data(self) -> dict:
        if self.data is None:
            raise httpx.ConnectError("no game")
        return self.data


@pytest.fixture
def caster(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(controller_module, "monotonic", lambda: now[0])
    room, states = RoomMatch(lambda: now[0]), []
    app = AppController(AppSettings(), states.append, lambda _text: None, room_match=room)
    app._live_client = game = Game()
    app._get_lcu_client = lambda: None

    async def nothing(*_args: object) -> None:
        return None

    app._static_data.champion = nothing
    app._static_data.ensure_item_assets = nothing

    def poll(seconds: float = 2.0) -> MatchState:
        now[0] += seconds
        asyncio.run(app.poll_once())
        return states[-1]

    return room, game, poll


def test_a_caster_without_a_game_sees_the_producers(caster) -> None:
    room, _game, poll = caster
    assert poll().source == "none"
    room.put(share(600, teams={"blue": "Archives", "red": "Library"}))
    state = poll()
    assert state.source == "room"
    assert state.blue_team.display_name == "Archives"
    assert len(state.players) == 10 and state.game_time_seconds == 600
    # Nothing on this PC may take it for a game here.
    assert not is_in_game(state)
    assert SpectatorClock().update(state) is False
    # The same share once more is no pause, two with the same clock are.
    assert not poll().game_stalled
    room.put(share(600))
    assert poll().game_stalled
    # League is not even open here, for longer than that takes to notice.
    for second in range(602, 640, 2):
        room.put(share(second))
        assert poll().source == "room"
    room.put({"data": None})
    ended = poll()
    assert ended.source == "none" and not is_in_game(ended)
    assert len(ended.players) == 10  # the last of it stays, as after a game of one's own


def test_the_casters_own_game_goes_first(caster) -> None:
    room, game, poll = caster
    room.put(share(600))
    assert poll().source == "room"
    game.data = match(550)
    assert poll().game_time_seconds == 550
    game.data = None
    room.put(share(604))
    state = poll()  # one missed answer
    assert state.source == "liveclient" and state.game_time_seconds == 550
    room.put(share(616))
    assert poll(12).source == "room"


# ── "Sync clock with producer" ─────────────────────────────────────────────
class League:
    """A spectator game with a playback control, on a clock of its own."""

    def __init__(self, at: float, head: float = 3000.0, seek_costs: float = 1.5) -> None:
        self.now, self.at, self.head, self.seek_costs = 0.0, at, head, seek_costs
        self.speed, self.paused, self.control = 1.0, False, True
        self.data = match()
        self.sets: list[dict] = []

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if not self.paused:
            self.at += seconds * self.speed

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sleep(0.01)
        if request.url.path.endswith("allgamedata"):
            return httpx.Response(200, json=self.data)
        if not self.control:
            return httpx.Response(404)
        if request.method == "POST":
            values = json.loads(request.content)
            self.sets.append(values)
            if "time" in values:
                assert values["time"] <= self.head
                self.at = values["time"]
                self.now += self.seek_costs  # it stands still while it loads
            self.speed = values.get("speed", self.speed)
            self.paused = values.get("paused", self.paused)
        return httpx.Response(
            200,
            json={
                "time": self.at,
                "length": self.head,
                "speed": self.speed,
                "paused": self.paused,
                "seeking": False,
            },
        )


def sync(league: League, producer_at: float, paused: bool = False, **more: object) -> str:
    def clock() -> float:
        return producer_at + (0 if paused else league.now)

    job = PlaybackSync(
        clock,
        transport=httpx.MockTransport(league),
        clock=lambda: league.now,
        sleep=league.sleep,
        **more,
    )
    text = job.run(clean_match(match()), paused)
    league.off = clock() - league.at
    return text


@pytest.mark.parametrize("start", [500.0, 590.0, 598.8, 600.1, 601.5, 640.0, 1200.0])
def test_the_game_ends_up_at_the_producers_moment(start: float) -> None:
    league = League(at=start)
    assert "in step" in sync(league, 600.0)
    assert abs(league.off) < 0.35
    assert league.speed == 1.0 and not league.paused


def test_a_small_difference_needs_no_jump() -> None:
    league = League(at=599.0)
    sync(league, 600.0)
    assert not [values for values in league.sets if "time" in values]


def test_a_paused_game_runs_again() -> None:
    league = League(at=500.0)
    league.paused = True
    assert "in step" in sync(league, 600.0)
    assert not league.paused


def test_a_paused_producer_does_not_leave_the_caster_paused() -> None:
    league = League(at=500.0)
    assert "paused" in sync(league, 600.0, paused=True)
    assert not league.paused


def test_it_says_when_the_match_has_not_come_that_far_here() -> None:
    league = League(at=500.0, head=540.0)
    assert "As close as your game can get" in sync(league, 600.0)


def test_another_match_or_ones_own_is_left_alone() -> None:
    league = League(at=500.0)
    league.data = match(champion="Zed")
    with pytest.raises(SyncError, match="different match"):
        sync(league, 600.0)
    league.data = {**match(), "activePlayer": {"riotId": "Me#NA1"}}
    with pytest.raises(SyncError, match="playing"):
        sync(league, 600.0)
    assert league.sets == []


def test_leagues_setting_is_switched_on_when_it_is_missing() -> None:
    league = League(at=500.0)
    league.control = False
    asked = []
    with pytest.raises(SyncError, match="just switched it on"):
        sync(league, 600.0, switch_on=lambda: asked.append(1) or True)
    with pytest.raises(SyncError, match="could not"):
        sync(league, 600.0, switch_on=lambda: False)
    assert asked == [1]
    with pytest.raises(SyncError, match="Settings → Interface"):
        sync(league, 600.0, allowed=False, switch_on=lambda: asked.append(2) or True)
    assert asked == [1]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("[General]\r\nWidth=1920\r\n", "[General]\r\nEnableReplayApi=1\r\nWidth=1920\r\n"),
        ("[General]\nEnableReplayApi=0\nA=1\n", "[General]\nEnableReplayApi=1\nA=1\n"),
        ("[HUD]\nA=1\n", "[General]\nEnableReplayApi=1\n[HUD]\nA=1\n"),
        ("[HUD]\r\nA=1\r\n[General]", "[HUD]\r\nA=1\r\n[General]\r\nEnableReplayApi=1\r\n"),
        ("", "[General]\nEnableReplayApi=1\n"),
    ],
)
def test_only_that_setting_changes(before: str, after: str) -> None:
    assert with_playback_control(before) == after
    assert with_playback_control(after) == after


def test_the_file_keeps_every_other_byte(tmp_path) -> None:
    path = tmp_path / "game.cfg"
    path.write_bytes(b"[General]\r\nName=\xe9\xff\r\n")
    assert switch_playback_control_on(path)
    assert path.read_bytes() == b"[General]\r\nEnableReplayApi=1\r\nName=\xe9\xff\r\n"
    assert [p.name for p in tmp_path.iterdir()] == ["game.cfg"]
    assert not switch_playback_control_on(tmp_path / "missing.cfg")


def test_league_is_found_on_any_drive_while_it_is_closed(tmp_path, monkeypatch) -> None:
    league = tmp_path / "Riot Games" / "League of Legends"
    (league / "Config").mkdir(parents=True)
    settings = league / "Config" / "game.cfg"
    settings.write_text("[General]\nEnableReplayApi=0\n")
    record = tmp_path / "product_settings.yaml"
    record.write_text(
        f'locale: "en_US"\nproduct_install_full_path: "{league.as_posix()}"\n'
        f'product_install_root: "{tmp_path.as_posix()}"\n'
    )
    monkeypatch.setattr(playback_sync, "RIOTS_RECORD", record)
    monkeypatch.setattr(playback_sync.psutil, "process_iter", lambda _: [])
    assert playback_sync.game_settings_file() == settings
    assert playback_sync.describe_playback_control() == f"Now off in {league}."
    assert switch_playback_control_on()
    assert playback_sync.describe_playback_control() == f"Now on in {league}."
    record.unlink()
    assert playback_sync.recorded_league_folder() is None


def test_settings_say_so_when_league_is_not_found(monkeypatch) -> None:
    monkeypatch.setattr(playback_sync, "RIOTS_RECORD", Path("no such file"))
    monkeypatch.setattr(playback_sync, "game_settings_file", lambda: None)
    assert "did not find League" in playback_sync.describe_playback_control()
    assert not switch_playback_control_on()


# ── the page and the bar ───────────────────────────────────────────────────
class Link:
    connected, shares_match, gave_up = True, True, False
    assigned_name = "me"

    def __init__(self) -> None:
        self.sent: list[dict] = []

    def send_match(self, message: dict) -> bool:
        self.sent.append(message)
        return True

    def send(self, *_args: object, **_more: object) -> None: ...

    def stop(self) -> None: ...


@pytest.fixture
def page(qapp, monkeypatch):
    from league_cast_assist.ui import telestrator_page

    monkeypatch.setattr(telestrator_page, "save_settings", lambda _settings: None)
    settings = AppSettings()
    settings.ui.role = "producer"
    page = telestrator_page.TelestratorPage(settings)
    page._share_timer.stop()
    page._link = Link()
    room, own = RoomMatch(), [(0.2, match())]
    page.set_match_sharing(room, lambda: own[0], lambda: {"blue": "A", "red": "B"})
    yield page, room, own
    page.shutdown()
    page.deleteLater()
    qapp.processEvents()


def test_sharing_is_on_by_default_and_sends_each_sample_once(page) -> None:
    page, _room, own = page
    link = page._link
    assert page._share_check.isChecked()
    page._share_match()
    page._share_match()
    assert len(link.sent) == 1
    assert link.sent[0]["lead"] is True and link.sent[0]["age"] == 0.2
    assert "activePlayer" not in link.sent[0]["data"]
    own[0] = (0.0, match(602))
    page._share_match()
    assert len(link.sent) == 2
    page._share_check.setChecked(False)
    assert link.sent[-1] == {"data": None}
    page._share_match()
    assert len(link.sent) == 3


def test_who_shares(page) -> None:
    page, room, own = page
    link, settings = page._link, page._settings
    settings.ui.role = "caster"
    page._share_match()
    assert link.sent == []
    # "Both": shares, but steps back for the producer, unless the room is their own.
    settings.ui.role = "both"
    room.put({**share(), "from": "prod"})
    page._share_match()
    assert link.sent == [] and "prod shares" in page._share_status.text()
    room.put({**share(lead=False), "from": "watcher"})
    page._share_match()
    assert link.sent == []
    page._new_room_code()
    page._share_match()
    assert link.sent[-1]["lead"] is True
    # Never from inside a match one plays.
    own[0] = (0.0, {**match(), "activePlayer": {"riotId": "Me#NA1"}})
    page._share_match()
    assert link.sent[-1] == {"data": None}


def test_the_bar_shows_up_with_a_shared_match_and_syncs(qapp) -> None:
    from league_cast_assist.ui.room_match_bar import RoomMatchBar

    done: list[tuple] = []

    class Sync:
        def __init__(self, clock, allowed: bool) -> None:  # noqa: ANN001
            self.clock = clock
            assert allowed

        def run(self, data: dict, paused: bool) -> str:
            done.append((data["gameData"]["gameTime"], paused, self.clock()))
            return "In step."

    room = RoomMatch()
    bar = RoomMatchBar(room, 3, Sync)
    assert bar.isHidden() and room.delay == 3
    room.put({**share(605), "from": "prod"})
    bar.refresh()
    assert not bar.isHidden()
    assert "in a moment. prod is at 10:05" in bar.text.text()  # 3 s later, as set
    room.delay = 0
    bar.refresh()
    assert "Match from prod, at 10:05" in bar.text.text()
    assert not bar.sync.isEnabled() and not bar.delay.isHidden()
    bar.on_match_state(MatchState(source="liveclient"))
    assert bar.sync.isEnabled() and bar.delay.isHidden()
    bar.sync.click()
    assert not bar.sync.isEnabled()
    until = time.monotonic() + 5
    while bar._busy and time.monotonic() < until:
        qapp.processEvents()
    assert done and done[0][:2] == (605, False)
    assert bar.text.text() == "In step." and bar.sync.isEnabled()
    bar.on_match_state(MatchState(source="liveclient", playing=True))
    assert not bar.sync.isEnabled()
    bar._timer.stop()
    bar.deleteLater()
    qapp.processEvents()
