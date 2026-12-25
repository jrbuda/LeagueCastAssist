"""What must keep working when something around LCA does not."""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
from test_hub_client import hub, ring, window_parts  # noqa: F401 (fixtures)

from league_cast_assist.config import AppSettings
from league_cast_assist.data.controller import AppController
from league_cast_assist.data.match_state import MatchStateReducer, champion_name_of
from league_cast_assist.single_instance import SingleInstance
from league_cast_assist.ui.main_window import MainWindow


def players(*names: str) -> list[dict]:
    return [{"riotId": name, "team": "ORDER", "championName": "Ahri"} for name in names]


def test_the_second_lca_brings_the_first_to_the_front(qapp) -> None:  # noqa: ANN001
    name = f"lca-test-{uuid.uuid4().hex}"
    first = SingleInstance(name)
    asked = []
    first.asked_to_show.connect(lambda: asked.append(True))
    second = SingleInstance(name)
    qapp.processEvents()
    assert first.first and not second.first
    assert asked == [True]
    first._server.close()
    assert SingleInstance(name).first


@pytest.mark.anyio
async def test_live_data_flows_while_pictures_are_downloaded(monkeypatch) -> None:  # noqa: ANN001
    seen: list[dict] = []
    settings = AppSettings()
    settings.polling.live_client_seconds = 0.5
    controller = AppController(
        settings,
        state_callback=lambda _: None,
        status_callback=lambda _: None,
        live_data_callback=seen.append,
    )

    async def game() -> dict:
        return {"gameData": {"gameTime": 5.0}}

    async def slow_download() -> None:
        await asyncio.sleep(1.2)
        controller.stop()

    monkeypatch.setattr(controller._live_client, "all_game_data", game)
    monkeypatch.setattr(controller, "_initialize_static_data", slow_download)

    async def nothing() -> None:
        seen_before.append(len(seen))

    seen_before: list[int] = []
    monkeypatch.setattr(controller, "poll_once", nothing)
    await controller.run()
    assert seen_before[0] >= 1  # the game was read before the first normal poll


@pytest.mark.anyio
async def test_the_graph_starts_again_with_other_players() -> None:
    reducer = MatchStateReducer.__new__(MatchStateReducer)
    reducer.__dict__["_lineup"] = set()
    reducer.__dict__["_last_sample_monotonic"] = 5.0

    class State:
        item_value_samples = ["old"]

    reducer.__dict__["_state"] = State()
    reducer._forget_other_game(players("A#1", "B#1"))
    assert State.item_value_samples == ["old"] and reducer._state.item_value_samples == ["old"]
    reducer._forget_other_game(players("A#1"))  # one still loads
    assert reducer._state.item_value_samples == ["old"]
    reducer._forget_other_game(players("C#1", "D#1"))
    assert reducer._state.item_value_samples == []


def test_champions_are_known_in_every_language() -> None:
    raw = {"championName": "Ари", "rawChampionName": "game_character_displayname_Ahri"}
    assert "Ahri" in str(champion_name_of(raw))
    assert champion_name_of({"championName": "Ahri"}) == "Ahri"


@pytest.fixture
def window(qapp, window_parts):  # noqa: ANN001, ANN201, F811
    built = MainWindow(window_parts, show_onboarding=False)
    yield built
    built._may_close = True
    built.close()
    built.deleteLater()
    qapp.processEvents()


class Claims:
    live = True
    claim = {"channel": "bigbuda"}

    def __getattr__(self, _name):  # noqa: ANN001, ANN204
        return lambda *_a, **_k: None


def test_closing_with_a_claim_is_asked(window, monkeypatch) -> None:  # noqa: ANN001
    real = window._control_page.claim_session
    monkeypatch.setattr(window._control_page, "claim_session", Claims())
    asked = []
    window.confirm_close = lambda channel: asked.append(channel) or False
    assert window.close() is False and asked == ["bigbuda"] and not window._closing
    window._allow_close()  # Windows shuts down: no question then
    monkeypatch.setattr(window._control_page, "claim_session", real)


def test_messages_are_not_wiped_by_the_next_poll(window) -> None:  # noqa: ANN001
    window._say("Installing app update")
    window._league_status.setText("League client not connected")
    assert window.statusBar().currentMessage() == "Installing app update"


def test_come_to_front(window) -> None:  # noqa: ANN001
    window.come_to_front()
    assert window.isVisible()


@pytest.mark.anyio
async def test_an_update_without_a_checksum_is_refused() -> None:
    from league_cast_assist import update

    asset = update.ReleaseAsset("LeagueCastAssist.exe", "https://x.test/a.exe", 1)
    async with httpx.AsyncClient() as client:
        assert await update._expected_sha256(client, asset) is None


def test_a_new_install_starts_without_old_plays(window) -> None:  # noqa: ANN001
    page = window._music_page
    assert page._library.songs and page._library.play_history() == []
    assert page._library_stack.currentIndex() == 1  # the songs are not on this PC yet
    said = []
    page.status_message.connect(said.append)
    page.start_break()
    assert "not on this PC yet" in said[-1]
