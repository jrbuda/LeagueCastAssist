"""Publishing the roster: the port of bridge.py's normalize, the schedule, and the Overlay tab."""

# ruff: noqa: F811

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_claims import CHANNEL, unreachable
from test_hub_client import Clock, browser, client, clock, hub, make_client, ring  # noqa: F401
from test_voicebots import wait_for

from league_cast_assist.config import AppSettings
from league_cast_assist.data.controller import AppController
from league_cast_assist.hub.claims import ClaimSession
from league_cast_assist.overlay.normalize import DISCONNECTED, normalize
from league_cast_assist.overlay.publisher import LiveGame, OverlayPublisher
from league_cast_assist.ui.control_page import ControlPage
from league_cast_assist.ui.hub_session import HubSession
from league_cast_assist.ui.overlay_page import OverlayPage

SECOND = "thearchiveslol2"
FIXTURES = Path(__file__).parent / "fixtures" / "overlay"


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


# ── normalize ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("name", ["normal", "missing_positions", "empty"])
def test_golden_files(name) -> None:  # noqa: ANN001
    """The outputs are what bridge.py itself (TATwitchHoverExtension 25bf162) made of them."""
    assert normalize(fixture(f"{name}.input")) == fixture(f"{name}.output")


# ── the publisher ───────────────────────────────────────────────────────────
class FakeHub:
    """Gives out claims. The key names the claim's channel and the renewal it came from."""

    def __init__(self) -> None:
        self.claim: dict[str, Any] = {}
        self.renewals = 0
        self.fail: Exception | None = None
        self.hold: threading.Event | None = None

    def request(self, method: str, path: str, json: Any = None, **_kw: Any) -> Any:  # noqa: A002
        if method == "DELETE":
            return {"ok": True}
        if path == "/claims":
            self.claim = {"id": "clm_1", "channel": json["channel"], "name": "BigBuda"}
            self.claim["resources"] = list(json["resources"])
        elif method == "PATCH":
            left = [r for r in self.claim["resources"] if r not in json["remove"]]
            self.claim = {**self.claim, "resources": left + json["add"]}
        else:
            if self.hold is not None:
                self.hold.wait(5)
            if self.fail is not None:
                raise self.fail
            self.renewals += 1
        keys = {"overlay": f"secret-{self.claim['channel']}-{self.renewals}"}
        return {"claim": dict(self.claim), "claim_tokens": keys, "renew_every_seconds": 30}


class FakeRelay:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.published: list[tuple[float, str, dict[str, Any]]] = []
        self.keys: list[str] = []
        self.tries: list[float] = []
        self.answer: Any = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/health":
            assert "Authorization" not in request.headers
            entries = [
                {"channel": c, "ageSeconds": 1.2, "stale": False}
                for c in dict.fromkeys(c for _t, c, _b in self.published)
            ]
            return httpx.Response(200, json={"ok": True, "channels": entries})
        assert (request.method, request.url.path) == ("POST", "/api/publish")
        assert "secret" not in str(request.url)
        self.tries.append(self.clock.now)
        if isinstance(self.answer, Exception):
            raise self.answer
        if self.answer is not None:
            return self.answer
        channel = request.url.params["channel"]
        key = request.headers["Authorization"].removeprefix("Bearer ")
        assert key.startswith(f"secret-{channel}-")  # as the real relay checks it
        self.keys.append(key)
        self.published.append((self.clock.now, channel, json.loads(request.content)))
        return httpx.Response(200, json={"ok": True, "channel": channel})


class Rig:
    """One LCA: its claim, its game and its publisher, on one clock."""

    def __init__(self, clock: Clock, relay: FakeRelay) -> None:
        self.clock = clock
        self.hub = FakeHub()
        self.claims = ClaimSession(self.hub, clock=clock, start_thread=False)  # type: ignore[arg-type]
        self.game = LiveGame(clock)
        self.publisher = OverlayPublisher(
            self.claims, self.game, clock=clock, start_thread=False,
            http=httpx.Client(transport=httpx.MockTransport(relay)),
        )  # fmt: skip
        self.playing: dict[str, Any] | None = fixture("normal.input")

    def claim(self, channel: str = CHANNEL, *more: str) -> None:
        self.claims.create(channel, [f"overlay:{channel}", *more])

    def step(self) -> None:
        if self.playing is not None:
            self.game.update(self.playing)
        self.claims.tick()
        self.publisher.tick()

    def run(self, seconds: float) -> None:
        for _ in range(int(seconds * 2)):
            self.clock.now += 0.5
            self.step()


@pytest.fixture
def relay(clock) -> FakeRelay:  # noqa: ANN001
    return FakeRelay(clock)


@pytest.fixture
def rig(clock, relay) -> Rig:  # noqa: ANN001
    return Rig(clock, relay)


def gaps(times: list[float]) -> list[float]:
    return [b - a for a, b in zip(times, times[1:], strict=False)]


def test_every_5_seconds_also_when_nothing_changed(rig, relay) -> None:  # noqa: ANN001
    rig.claim()
    rig.run(60)
    times = [t for t, _c, _b in relay.published]
    assert len(times) == 12 and set(gaps(times)) == {5.0}
    assert all(body == fixture("normal.output") for _t, _c, body in relay.published)
    # The newest key each time: the claim was renewed after 30 s.
    assert relay.keys[0].endswith("-0") and relay.keys[-1].endswith("-1")
    assert rig.publisher.last.in_game and rig.publisher.last.error == ""


@pytest.mark.parametrize("answer", [
    httpx.ConnectError("down"),
    httpx.Response(502, text="<html>"),
    httpx.Response(401, json={"ok": False, "error": "token_invalid", "detail": "No."}),
    httpx.Response(200, json=[]),
], ids=["offline", "proxy", "refused", "nonsense"])  # fmt: skip
def test_backs_off_and_recovers(rig, relay, answer) -> None:  # noqa: ANN001
    rig.claim()
    relay.answer = answer
    rig.run(100)
    assert gaps(relay.tries) == [5.0, 10.0, 20.0, 30.0, 30.0]
    assert rig.publisher.last.error
    relay.answer = None
    rig.run(40)
    assert set(gaps([t for t, _c, _b in relay.published])) == {5.0}
    assert rig.publisher.last.error == ""
    relay.tries.clear()
    relay.answer = answer
    rig.run(20)
    assert gaps(relay.tries)[:2] == [5.0, 10.0]  # from the start again


@pytest.mark.parametrize("how", ["released", "resource removed", "ended by the hub", "hub lost"])
def test_stops_with_the_claim(rig, relay, how) -> None:  # noqa: ANN001
    rig.claim(CHANNEL, "voicebots")
    rig.run(12)
    lost = rig.clock.now
    if how == "released":
        rig.claims.release()
    elif how == "resource removed":
        rig.claims.change([], [f"overlay:{CHANNEL}"])
        assert rig.claims.live
    elif how == "ended by the hub":
        rig.claims._end("force-released")
    else:
        rig.hub.fail = unreachable()
        rig.run(120)
        lost = rig.claims._last_good + 90
    rig.run(60)
    assert max(relay.tries) < lost + 5
    assert not rig.claims.holds(f"overlay:{CHANNEL}")
    assert rig.publisher.channel is None and rig.publisher.last is None


def test_nothing_is_sent_without_the_overlay(rig, relay) -> None:  # noqa: ANN001
    rig.run(20)
    rig.claims.create(CHANNEL, ["voicebots", f"autostream:{CHANNEL}"])
    rig.run(20)
    assert relay.tries == []


def test_the_url_always_names_the_claims_channel(clock, relay) -> None:  # noqa: ANN001
    first, second = Rig(clock, relay), Rig(clock, relay)
    first.playing = {**first.playing, "gameData": {"gameTime": 1.0}}
    second.playing = {**second.playing, "gameData": {"gameTime": 2.0}}
    first.claim(CHANNEL)
    second.claim(SECOND)
    for _ in range(40):
        clock.now += 0.5
        first.step()
        second.step()
    seen = {(channel, body["gameTimeSeconds"]) for _t, channel, body in relay.published}
    assert seen == {(CHANNEL, 1.0), (SECOND, 2.0)}

    relay.published.clear()
    first.claims.release()
    second.claims.release()
    first.claim(SECOND)  # they change places; FakeRelay checks the key belongs to the channel
    first.run(6)
    assert {channel for _t, channel, _b in relay.published} == {SECOND}
    assert relay.published[0][0] == clock.now - 5.5  # at once, not when the old turn comes


def test_a_new_claim_does_not_wait_for_the_old_backoff(rig, relay) -> None:  # noqa: ANN001
    rig.claim()
    relay.answer = httpx.ConnectError("down")
    rig.run(40)
    rig.claims.release()
    rig.run(1)
    relay.answer = None
    rig.claim()
    rig.run(1)
    assert len(relay.published) == 1


def test_the_end_of_the_game_is_published(rig, relay) -> None:  # noqa: ANN001
    rig.claim()
    rig.run(11)
    rig.playing = None
    ended = rig.clock.now
    rig.run(30)
    after = [(t - ended, body) for t, _c, body in relay.published if t > ended]
    assert after[0][1]["connected"] is True  # one missed poll is not the end
    assert all(body == DISCONNECTED for t, body in after if t > 10)
    assert after[-1][0] > 20 and set(gaps([t for t, _b in after])) == {5.0}
    assert not rig.publisher.last.in_game
    rig.playing = fixture("normal.input")
    rig.run(6)
    assert relay.published[-1][2]["connected"] is True


def test_a_hub_that_hangs_does_not_hold_up_publishing(rig, relay) -> None:  # noqa: ANN001
    rig.claim()
    rig.run(29)
    rig.hub.hold = threading.Event()
    rig.clock.now += 1
    renewing = threading.Thread(target=rig.claims.tick)
    renewing.start()
    before = len(relay.published)
    try:
        for _ in range(20):
            rig.clock.now += 0.5
            worker = threading.Thread(target=rig.publisher.tick, daemon=True)
            worker.start()
            worker.join(2)
            assert not worker.is_alive()
        assert renewing.is_alive()
        assert len(relay.published) >= before + 2
    finally:
        rig.hub.hold.set()
        renewing.join()


def test_a_claim_without_a_key_is_an_error_not_a_request(rig, relay) -> None:  # noqa: ANN001
    rig.claim()
    rig.claims._tokens = {"voicebots": "secret"}
    rig.run(1)
    assert relay.tries == [] and rig.publisher.last.error


def test_no_key_is_logged(rig, relay, caplog) -> None:  # noqa: ANN001
    caplog.set_level(logging.DEBUG)
    rig.claim()
    rig.run(6)
    relay.answer = httpx.ConnectError("down")
    rig.run(40)
    assert "Overlay publish failed" in caplog.text and "secret" not in caplog.text


def test_the_poll_loop_hands_over_what_the_client_said(monkeypatch) -> None:  # noqa: ANN001
    game = LiveGame()
    controller = AppController(
        AppSettings(), lambda _s: None, lambda _s: None, live_data_callback=game.update
    )
    raw = fixture("normal.input")

    async def poll() -> None:
        monkeypatch.setattr(controller._live_client, "all_game_data", answer)
        monkeypatch.setattr(controller, "_get_lcu_client", lambda: None)
        monkeypatch.setattr(controller._reducer, "apply_live_client_data", broken)
        await controller.poll_once()

    async def answer() -> dict[str, Any]:
        return raw

    async def broken(_payload: object) -> None:
        raise ValueError  # the overlay does not depend on the Match page

    assert game.roster() == DISCONNECTED
    asyncio.run(poll())
    assert game.roster() == fixture("normal.output")


# ── the page ────────────────────────────────────────────────────────────────
@pytest.fixture
def page(qapp, rig):  # noqa: ANN001, ANN201
    page = OverlayPage(rig.publisher)
    rig.publisher._on_change = page.render_all
    page.show()
    page._timer.stop()  # the tests say when to ask
    yield page
    page.shutdown()
    wait_for(lambda: not page.workers)
    page.hide()
    page.deleteLater()


def shown(page: OverlayPage) -> tuple[str, ...]:
    return tuple(x.text() for x in (page.channel, page.publishing, page.last, page.relay))


def test_the_page_follows_the_publisher(page, rig, relay) -> None:  # noqa: ANN001
    assert shown(page) == ("–", "Off", "–", "–") and not page.hint.isHidden()
    page.refresh()
    assert page.workers == []  # no channel, so nothing to ask

    rig.claim()
    rig.run(1)
    page.refresh()
    wait_for(lambda: not page.workers)
    channel, on, last, health = shown(page)
    assert (channel, on) == (CHANNEL, "On") and last.endswith("Game sent")
    assert health == "Receiving, last received 1.2 s ago" and page.hint.isHidden()

    rig.playing = None
    rig.run(20)
    assert page.last.text().endswith("Sent: no game running")
    relay.answer = httpx.ConnectError("down")
    rig.run(6)
    assert page.last.text().endswith("Could not reach the overlay relay.")

    rig.claims.release()
    rig.run(1)
    assert shown(page) == ("–", "Off", "–", "–")
    relay.answer = None
    rig.claim(SECOND)
    page.render_all()
    assert page.relay.text() == "–"  # never the other channel's


def test_it_is_a_tab_for_signed_in_users(qapp, hub, ring) -> None:  # noqa: ANN001
    client = make_client(hub, ring)
    session = HubSession(client)
    control = ControlPage(session)
    index = control.tabs.indexOf(control.overlay_page)
    assert control.tabs.tabText(index) == "Overlay" and not control.tabs.isTabVisible(index)
    client.sign_in(browser)
    session.changed.emit()
    assert control.tabs.isTabVisible(index)
    control.shutdown()
    assert control._publisher._stop.is_set()


def test_a_game_without_roles_keeps_its_order_and_says_so(page, rig, relay) -> None:  # noqa: ANN001
    """Sorted by name, a card would sit beside another player's portrait."""
    rig.claim()
    rig.run(1)
    assert page.order.isHidden()
    game = fixture("normal.input")
    rig.playing = {**game, "allPlayers": [{**p, "position": ""} for p in game["allPlayers"]]}
    rig.run(6)
    assert not page.order.isHidden()
    for side, riot_side in (("blue", "ORDER"), ("red", "CHAOS")):
        as_listed = [p["riotId"] for p in game["allPlayers"] if p["team"] == riot_side]
        assert [p["displayName"] for p in normalize(rig.playing)[side]] == as_listed
    rig.playing = None
    rig.run(20)
    assert page.order.isHidden()
