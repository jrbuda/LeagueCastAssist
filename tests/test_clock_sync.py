"""Clock sync: reading both clocks, noticing a new game, and the box on the VoiceBots tab."""

# ruff: noqa: F811

from __future__ import annotations

import pytest
from test_claims import CHANNEL
from test_voicebots import (  # noqa: F401
    CLAIM,
    api,
    claims,
    hub,
    idle,
    page,
    panel,
    ring,
    session,
)

from league_cast_assist.hub.clock_sync import (
    SpectatorClock,
    format_clock,
    parse_clock,
    spectator_seconds,
)
from league_cast_assist.models import MatchState, PlayerState

BLUE = [("Ana", "Ahri"), ("Bo", "Jinx"), ("Cy", "Lux"), ("Di", "Vi"), ("Ed", "Zed")]


def state(
    game_time: float | None, polled_at: float | None, players=BLUE, **extra  # noqa: ANN001, ANN003
) -> MatchState:
    match = MatchState(
        source="liveclient", game_time_seconds=game_time, game_time_polled_at=polled_at
    )
    match.blue_team.players = [PlayerState(stable_key=k, champion_name=c) for k, c in players]
    return match.model_copy(update=extra)


# ── reading a clock ─────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("text", "seconds"),
    [("0:00", 0), ("5:07", 307), ("12:34", 754), (" 12:34 ", 754), ("72:10", 4330),
     ("1:02:03", 3723), ("23:59:59", 86399)],
)  # fmt: skip
def test_parse_clock(text, seconds) -> None:  # noqa: ANN001
    assert parse_clock(text) == seconds


@pytest.mark.parametrize(
    "text",
    ["", "12", "-1:00", "1:-5", "1:60", "1:5", "1:60:00", "24:00:00", "1440:00", "a:bc", "1:2:3:4",
     "12.34", "12:34.5", "١:٠٠"],
)  # fmt: skip
def test_parse_clock_refuses(text) -> None:  # noqa: ANN001
    with pytest.raises(ValueError, match="clock"):
        parse_clock(text)


def test_format_clock() -> None:
    assert [format_clock(s) for s in (0, 65.9, 3723)] == ["0:00", "1:05", "1:02:03"]


def test_spectator_seconds_adds_the_age_of_the_poll() -> None:
    assert spectator_seconds(600.0, polled_at=100.0, now=101.5) == 601.5


# ── following the game client ───────────────────────────────────────────────
def test_the_clock_runs_on_between_polls_and_stops_with_the_client() -> None:
    clock = SpectatorClock()
    assert clock.seconds(0) is None
    clock.update(state(600, 100))
    assert clock.seconds(101.5) == 601.5
    clock.update(state(600, 100))  # the same answer again: the client did not reply
    assert clock.seconds(110.1) is None


def test_a_paused_game_does_not_run_on() -> None:
    clock = SpectatorClock()
    clock.update(state(600, 100, game_stalled=True))
    assert clock.seconds(101.5) == 600


@pytest.mark.parametrize(
    ("game_time", "players", "new"),
    [
        (602, BLUE, False),
        (5, BLUE, False),  # rewound to watch it again, however far
        (602, [*BLUE[:4], ("Fay", "Zed")], False),  # one name read differently
        (602, [], False),  # still loading
        (900, [("Gus", "Ahri"), ("Hal", "Jinx"), ("Ivy", "Lux")], True),
        (900, [(name, "Teemo") for name, _ in BLUE], True),  # same players, next game
    ],
)
def test_new_game(game_time, players, new) -> None:  # noqa: ANN001
    clock = SpectatorClock()
    assert clock.update(state(600, 100)) is False  # the first one is not a change
    assert clock.update(state(game_time, 102, players)) is new
    assert clock.update(state(game_time + 2, 104, players)) is False  # once only


OTHERS = [("Gus", "Ahri"), ("Hal", "Jinx"), ("Ivy", "Lux")]


def test_the_match_id_decides() -> None:
    clock = SpectatorClock()
    clock.update(state(600, 100, match_id=1))
    assert clock.update(state(5, 200, OTHERS, match_id=1)) is False  # whatever else changed
    assert clock.update(state(7, 202, OTHERS, match_id=2)) is True  # same draft, no gap
    assert clock.update(state(9, 204, OTHERS, match_id=2)) is False


def test_a_match_id_that_comes_or_goes_is_no_new_game() -> None:
    clock = SpectatorClock()
    steps = [(600, None), (602, 1), (604, None), (606, 1)]
    for at, (game_time, match_id) in enumerate(steps, 100):
        assert clock.update(state(game_time, at, match_id=match_id)) is False
    assert clock.update(state(608, 104)) is False
    assert clock.update(state(610, 105, match_id=2)) is True  # changed while it was away


def test_a_new_game_is_reported_once_when_its_id_comes_late() -> None:
    clock = SpectatorClock()
    clock.update(state(600, 100, match_id=1))
    assert clock.update(state(5, 102, OTHERS)) is True
    assert clock.update(state(7, 104, OTHERS, match_id=2)) is False
    assert clock.update(state(9, 106, OTHERS, match_id=3)) is True


def test_a_reopened_client_is_a_new_game_only_from_earlier_on() -> None:
    clock = SpectatorClock()
    clock.update(state(600, 100))
    assert clock.update(state(700, 200)) is False  # reconnected to the same game
    assert clock.update(state(5, 300)) is True  # a remake, with the same draft


def test_drift_after_a_pause_and_a_rewind() -> None:
    clock = SpectatorClock()
    clock.update(state(600, 100))
    clock.mark_synced(600, 100)
    clock.update(state(640, 140))
    assert clock.drift(141) == 0
    clock.update(state(642, 142))
    clock.update(state(642, 202, game_stalled=True))  # paused for a minute
    assert clock.paused and clock.drift(202) == -60
    clock.update(state(644, 204))
    assert clock.drift(204) == -60  # still due after the pause
    clock.mark_synced(644, 204)
    clock.update(state(500, 206))  # rewinds
    assert clock.drift(206) == -146
    clock.update(state(656, 216))  # and goes back to where it was
    assert clock.drift(216) == 0
    clock.update(state(10, 218, [("Gus", "Ahri")] * 1 + [("Hal", "Jinx"), ("Ivy", "Lux")]))
    assert clock.drift(218) == 0  # another game: nothing to compare with


def test_the_debug_simulation_is_not_a_game() -> None:
    clock = SpectatorClock()
    clock.update(state(600, 100))
    assert clock.update(state(0, 102, source="debug")) is False
    assert clock.seconds(101) == 601


# ── the box ─────────────────────────────────────────────────────────────────
@pytest.fixture
def box(page):  # noqa: ANN001, ANN201
    page.clocks.now = lambda: 101.4
    page.clocks._timer.stop()
    return page.clocks


def test_send_reads_the_spectator_clock_at_the_click(box, page, claims, panel) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    answer = {"ok": True, "seconds": 99, "delaySeconds": 99, "results": [], "failed": []}
    panel.answers["POST /api/delay"] = (200, answer)
    page.on_match_state(state(600, 100))
    box.tick()
    assert box.spectator.text() == "Spectator 10:01"
    box.now = lambda: 103.4  # shown 2 s ago; the click counts, not the label
    box.live.setText("11:42")
    box.send.click()
    idle(page)
    body = {"liveSeconds": 702, "spectatorSeconds": 603, "scope": "all"}
    assert panel.posts() == [("/api/delay", body, CLAIM)]
    assert box.note.text() == "Delay set to 99 s."


def test_a_pause_stops_send_and_asks_for_a_new_sync(box, page, claims, panel) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    page.on_match_state(state(600, 100))
    box.tick()
    box.live.setText("11:42")
    box.send.click()
    idle(page)
    assert not box.drift.isVisible()
    page.on_match_state(state(602, 102))
    page.on_match_state(state(602, 162, game_stalled=True))
    box.now = lambda: 162.0
    box.tick()
    assert box.spectator.text() == "Spectator 10:02 (paused)"
    assert not box.send.isEnabled() and "once both games are running" in box.drift.text()
    box.live.returnPressed.emit()  # Enter is no way around it
    page.on_match_state(state(604, 164))
    box.now = lambda: 164.0
    box.tick()
    assert box.send.isEnabled() and box.drift.isVisible()
    assert "1:00 behind" in box.drift.text() and box.drift.text().endswith("Sync again.")
    box.send.click()
    idle(page)
    box.tick()
    assert not box.drift.isVisible()
    assert [path for path, _, _ in panel.posts()] == ["/api/delay"] * 2


def test_a_rewind_clears_nothing(box, page, claims, panel) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    page.on_match_state(state(1500, 100))
    page.on_match_state(state(60, 102))
    idle(page)
    assert panel.posts() == []


def test_a_bad_clock_is_explained_and_not_sent(box, page, claims, panel) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    page.on_match_state(state(600, 100))
    box.tick()
    box.live.setText("12:75")
    box.send.click()
    assert "not a clock" in box.note.text() and box.note.isVisible()
    assert panel.posts() == []


def test_the_panels_refusal_is_shown(box, page, claims, panel) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    refusal = "the live clock (500s) is not ahead of the spectator clock (601s)."
    panel.refuse("POST /api/delay", 400, "invalid_request", refusal)
    page.on_match_state(state(600, 100))
    box.tick()
    box.live.setText("8:20")
    box.live.returnPressed.emit()
    idle(page)
    assert box.note.text() == refusal


def test_clear(box, page, claims, panel) -> None:  # noqa: ANN001
    claims.create(CHANNEL, ["voicebots"])
    box.clear.click()
    idle(page)
    assert panel.posts() == [("/api/clocks/clear", {}, CLAIM)]


def test_no_game_and_no_claim(box, page, claims, panel) -> None:  # noqa: ANN001
    assert not box.isEnabled()
    claims.create(CHANNEL, ["voicebots"])
    assert box.isEnabled() and box.clear.isEnabled()
    assert box.spectator.text() == "No spectator game running" and not box.send.isEnabled()
    page.on_match_state(state(600, 100))
    box.tick()
    assert box.send.isEnabled()
    box.now = lambda: 111.0  # the game client went away
    box.tick()
    assert box.spectator.text() == "No spectator game running" and not box.send.isEnabled()
    claims._end("forced")
    assert not box.isEnabled()
    assert panel.posts() == []


def test_a_new_game_clears_once_and_only_with_the_claim(box, page, claims, panel) -> None:  # noqa: ANN001
    other = [("Gus", "Ahri"), ("Hal", "Jinx"), ("Ivy", "Lux")]
    page.on_match_state(state(1500, 100))
    page.on_match_state(state(5, 102, other))
    assert panel.posts() == []  # not ours to clear
    claims.create(CHANNEL, ["voicebots"])
    page.hide()  # also while another tab is on screen
    page.on_match_state(state(1500, 104))
    for seconds in range(3):
        page.on_match_state(state(5 + 2 * seconds, 106 + 2 * seconds))
        idle(page)
    assert panel.posts() == [("/api/clocks/clear", {}, CLAIM)]
