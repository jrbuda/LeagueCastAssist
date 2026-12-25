"""Holding a claim, the resource stream, and the Control tab, against fakes."""

# ruff: noqa: F811

from __future__ import annotations

import gc
import json
import threading
import time
from dataclasses import replace
from typing import Any

import httpx
import pytest
import test_sign_in_prompt as prompt_tests
from test_hub_client import (  # noqa: F401  (fixtures)
    BASE,
    BUDA,
    HOME,
    LOUNGE,
    Clock,
    FakeHub,
    FakeKeyring,
    browser,
    client,
    clock,
    dialog_for,
    hub,
    make_client,
    ring,
    settle,
    window_parts,
)

from league_cast_assist.hub.claims import (
    CLAIMED,
    ENDED,
    NONE,
    RENEW_FAILING,
    ClaimSession,
)
from league_cast_assist.hub.client import HubClient
from league_cast_assist.hub.errors import UNREACHABLE, HubError
from league_cast_assist.hub.resources import ResourceWatcher, parse_sse
from league_cast_assist.hub.token_store import TokenStore
from league_cast_assist.ui.control_page import NEEDS, ControlPage, conflict_text
from league_cast_assist.ui.hub_session import HubCall, HubSession

CHANNEL = "thearchiveslol"


def reply(resources: list[str], n: int = 1, claim_id: str = "clm_1") -> dict[str, Any]:
    return {
        "claim": {"id": claim_id, "channel": CHANNEL, "resources": resources, "name": "BigBuda"},
        "claim_tokens": {"voicebots": f"claim-secret-{n}"},
        "renew_every_seconds": 30,
    }


class FakeClaimHub:
    """Stands in for ``HubClient.request``; ``fail`` makes the next calls raise."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.fail: list[HubError] = []
        self.renewals = 0
        self.resources = ["voicebots"]
        self.create_error: HubError | None = None

    def request(self, method: str, path: str, json: Any = None, **_kw: Any) -> Any:  # noqa: A002
        self.calls.append((method, path, json))
        if self.fail:
            raise self.fail.pop(0)
        if method == "POST" and path == "/claims":
            if self.create_error is not None:
                raise self.create_error
            self.resources = list(json["resources"])
            return reply(self.resources)
        if path.endswith("/renew"):
            self.renewals += 1
            return reply(self.resources, n=self.renewals + 1)
        if method == "PATCH":
            self.resources = [r for r in self.resources if r not in json["remove"]] + json["add"]
            return reply(self.resources, n=99)
        if method == "DELETE":
            return {"ok": True}
        raise AssertionError(path)

    def renews(self) -> int:
        return sum(1 for _m, p, _b in self.calls if p.endswith("/renew"))


@pytest.fixture
def fake() -> FakeClaimHub:
    return FakeClaimHub()


@pytest.fixture
def held(fake, clock) -> ClaimSession:  # noqa: ANN001
    session = ClaimSession(fake, clock=clock, start_thread=False)  # type: ignore[arg-type]
    session.create(CHANNEL, ["voicebots"])
    return session


def unreachable() -> HubError:
    return HubError(0, UNREACHABLE, "Could not reach the hub.")


def advance(session: ClaimSession, clock: Clock, seconds: float) -> None:
    """Moves the clock forward half a second at a time, as the renew thread would."""
    for _ in range(int(seconds * 2)):
        clock.now += 0.5
        session.tick()


# ── ClaimSession ────────────────────────────────────────────────────────────
def test_create_holds_the_resources_and_token(held) -> None:  # noqa: ANN001
    assert held.state == CLAIMED
    assert held.holds("voicebots") and not held.holds("overlay:thearchiveslol")
    assert held.token_for("voicebots") == "claim-secret-1"
    assert held.token_for("overlay") is None


def test_renews_every_30_seconds_with_the_newest_token(held, fake, clock) -> None:  # noqa: ANN001
    advance(held, clock, 29.5)
    assert fake.renews() == 0
    advance(held, clock, 0.5)
    assert fake.renews() == 1
    assert held.token_for("voicebots") == "claim-secret-2"
    advance(held, clock, 30)
    assert fake.renews() == 2
    assert held.token_for("voicebots") == "claim-secret-3"


def test_failed_renew_retries_at_5_then_10_seconds(held, fake, clock) -> None:  # noqa: ANN001
    changes: list[str] = []
    held._on_change = lambda: changes.append(held.state)
    fake.fail = [unreachable(), unreachable()]
    advance(held, clock, 30)
    assert fake.renews() == 1 and held.state == RENEW_FAILING
    assert held.token_for("voicebots") == "claim-secret-1"  # still usable meanwhile
    advance(held, clock, 4.5)
    assert fake.renews() == 1
    advance(held, clock, 0.5)
    assert fake.renews() == 2
    advance(held, clock, 9.5)
    assert fake.renews() == 2
    advance(held, clock, 0.5)
    assert fake.renews() == 3
    assert held.state == CLAIMED  # survived two missed renews
    assert changes == [RENEW_FAILING, CLAIMED]


def test_server_errors_are_retried_too(held, fake, clock) -> None:  # noqa: ANN001
    fake.fail = [HubError(503, "unavailable", "Busy.")]
    advance(held, clock, 30)
    assert held.state == RENEW_FAILING
    advance(held, clock, 5)
    assert held.state == CLAIMED


def test_ends_90_seconds_after_the_last_good_renew(held, fake, clock) -> None:  # noqa: ANN001
    fake.fail = [unreachable()] * 100
    advance(held, clock, 89.5)
    assert held.state == RENEW_FAILING
    advance(held, clock, 0.5)
    assert held.state == ENDED
    assert held.end_reason == "the connection to the hub was lost"
    assert held.token_for("voicebots") is None
    calls = len(fake.calls)
    advance(held, clock, 60)
    assert len(fake.calls) == calls  # no more renews once ended


def test_claim_ended_on_renew_ends_it_at_once(held, fake, clock) -> None:  # noqa: ANN001
    fake.fail = [HubError(410, "claim_ended", "The claim has ended (forced).")]
    advance(held, clock, 30)
    assert held.state == ENDED
    assert held.end_reason == "The claim has ended (forced)."
    assert not held.holds("voicebots") and held.token_for("voicebots") is None


def test_already_claimed_by_you_adopts_that_claim(fake, clock) -> None:  # noqa: ANN001
    earlier = reply(["voicebots", "overlay:thearchiveslol"], claim_id="clm_old")["claim"]
    fake.create_error = HubError(409, "already_claimed_by_you", "Yours.", {"claim": earlier})
    fake.resources = earlier["resources"]
    session = ClaimSession(fake, clock=clock, start_thread=False)  # type: ignore[arg-type]
    session.create(CHANNEL, ["voicebots"])
    assert session.state == CLAIMED
    assert session.resources == ("voicebots", "overlay:thearchiveslol")
    assert fake.calls[-1][1] == "/claims/clm_old/renew"
    assert session.token_for("voicebots") is not None


def test_claimed_by_other_raises_with_every_conflict(fake, clock) -> None:  # noqa: ANN001
    conflicts = [
        {"resource": "voicebots", "name": "Ana", "channel": "thearchiveslol2"},
        {"resource": "pov-node:node1", "name": "Bo", "channel": "thearchiveslol3"},
    ]
    fake.create_error = HubError(409, "claimed_by_other", "x", {"conflicts": conflicts})
    session = ClaimSession(fake, clock=clock, start_thread=False)  # type: ignore[arg-type]
    with pytest.raises(HubError) as caught:
        session.create(CHANNEL, ["voicebots", "pov-node:node1"])
    assert session.state == NONE
    assert conflict_text(caught.value) == (
        "VoiceBots is held by Ana on thearchiveslol2\nnode1 is held by Bo on thearchiveslol3"
    )


def test_change_and_release(held, fake) -> None:  # noqa: ANN001
    held.change(["overlay:thearchiveslol"], [])
    assert held.resources == ("voicebots", "overlay:thearchiveslol")
    assert held.token_for("voicebots") == "claim-secret-99"
    held.release()
    assert held.state == NONE and held.claim_id is None
    assert fake.calls[-1][:2] == ("DELETE", "/claims/clm_1")


def test_removing_everything_ends_the_claim(held) -> None:  # noqa: ANN001
    held.change([], ["voicebots"])
    assert held.state == NONE


def test_release_on_exit_never_waits_long(held, fake) -> None:  # noqa: ANN001
    gate = threading.Event()
    original = fake.request

    def slow(method: str, path: str, **kw: Any) -> Any:
        gate.wait(5)
        return original(method, path, **kw)

    fake.request = slow  # type: ignore[method-assign]
    import time

    started = time.monotonic()
    held.release_within(0.2)
    assert time.monotonic() - started < 1
    gate.set()


def test_claim_tokens_are_never_logged(held, fake, clock, caplog) -> None:  # noqa: ANN001
    fake.fail = [unreachable()]
    with caplog.at_level("DEBUG"):
        advance(held, clock, 100)
        held.release()
    assert "claim-secret" not in caplog.text


# ── Server-Sent Events ──────────────────────────────────────────────────────
def test_sse_parser_joins_data_lines_and_skips_keepalives() -> None:
    lines = [
        ": keep-alive",
        "",
        "event: resources",
        'data: {"a":',
        "data: 1}",
        "",
        ": keep-alive\r\n",
        "\r\n",
        "data: plain",
        "",
    ]
    assert list(parse_sse(lines)) == [("resources", '{"a":\n1}'), ("message", "plain")]


def sse_hub(doc: dict, drops: list[int]) -> Any:
    """A hub whose event stream sends ``doc`` then closes; counts connections."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/hub")
        if path == "/auth/token":
            return FakeHub().pair(HOME["id"])
        assert path == "/resources/events"
        drops.append(1)
        body = f": keep-alive\n\nevent: resources\ndata: {json.dumps(doc)}\n\n"
        return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})

    return handler


def test_watcher_reconnects_after_the_stream_drops(ring) -> None:  # noqa: ANN001
    connects: list[int] = []
    http = httpx.Client(transport=httpx.MockTransport(sse_hub({"resources": []}, connects)))
    hub_client = HubClient(BASE, TokenStore(ring), http)
    hub_client.sign_in(browser)
    docs: list[dict] = []
    two = threading.Event()

    def on_doc(doc: dict) -> None:
        docs.append(doc)
        if len(docs) >= 2:
            two.set()

    watcher = ResourceWatcher(hub_client, on_doc, reconnect_after=0.05)
    watcher.start()
    try:
        assert two.wait(5)
    finally:
        watcher.stop()
    assert len(connects) >= 2
    assert docs[0] == {"resources": []}


# ── The Control tab ─────────────────────────────────────────────────────────
def doc(*entries: dict, stale: bool = False) -> dict:
    return {
        "channels": [CHANNEL, "thearchiveslol2"],
        "resources": list(entries),
        "nodes_stale_since": 1797800000 if stale else None,
    }


@pytest.fixture
def page(qapp, client, fake, clock) -> ControlPage:  # noqa: ANN001
    client.user = replace(client.user, scopes=tuple(NEEDS.values()))
    session = HubSession(client)
    control = ControlPage(session)
    control.claim_session.close()
    control.claim_session = ClaimSession(
        fake, on_change=control._claim_changed.emit, clock=clock, start_thread=False
    )  # type: ignore[arg-type]
    control._set_channels([CHANNEL, "thearchiveslol2"])
    control._channel.setCurrentText(CHANNEL)
    yield control
    control.deleteLater()


def box(page: ControlPage, rid: str) -> Any:
    return page._boxes[rid]


def test_signed_out_shows_only_sign_in(qapp, hub, ring) -> None:  # noqa: ANN001
    control = ControlPage(HubSession(make_client(hub, ring)))
    assert control._stack.currentIndex() == 0
    assert control._sign_in.text() == "Sign in with Discord"
    control.claim_session.close()


def test_resources_held_by_others_or_offline_are_disabled(page) -> None:  # noqa: ANN001
    held_by = {"claim_id": "clm_x", "name": "Ana", "channel": "thearchiveslol2"}
    page._on_doc(
        doc(
            {"id": "voicebots", "available": True, "held_by": held_by},
            {"id": "pov-node:node1", "available": False, "held_by": None},
            {"id": "pov-node:node2", "available": True, "held_by": None},
        )
    )
    assert box(page, "voicebots").text() == "VoiceBots (held by Ana on thearchiveslol2)"
    assert not box(page, "voicebots").isEnabled()
    assert box(page, "pov-node:node1").text() == "node1 (offline)"
    assert not box(page, "pov-node:node1").isEnabled()
    assert box(page, "pov-node:node2").isEnabled()
    assert box(page, f"overlay:{CHANNEL}").text() == "Overlay"
    assert page._stale.isHidden()
    page._on_doc(doc(stale=True))
    assert not page._stale.isHidden()


def test_only_one_of_autostream_and_three_lanes_is_ticked(page, fake) -> None:  # noqa: ANN001
    page._on_doc(doc())
    auto, lanes = f"autostream:{CHANNEL}", "threeview"
    assert box(page, lanes).text() == "Three-lane view"
    box(page, auto).setChecked(True)
    box(page, lanes).setChecked(True)
    assert box(page, lanes).isChecked() and not box(page, auto).isChecked()
    assert page._ticked == {lanes}
    page._channel.setCurrentText("thearchiveslol2")
    box(page, "autostream:thearchiveslol2").setChecked(True)
    assert page._ticked == {"autostream:thearchiveslol2"}


def nodes(**changed: dict) -> list[dict]:
    """Three free nodes, except for what is given."""
    free = {"available": True, "held_by": None}
    return [{"id": f"pov-node:node{n}", **free, **changed.get(f"node{n}", {})} for n in (1, 2, 3)]


def ticked_nodes(page: ControlPage) -> list[str]:
    return [rid[-5:] for rid in page._boxes if rid[:4] == "pov-" and box(page, rid).isChecked()]


def test_a_mode_picks_its_nodes(page) -> None:  # noqa: ANN001
    page._on_doc(doc(*nodes()))
    auto, lanes = box(page, f"autostream:{CHANNEL}"), box(page, "threeview")
    assert ticked_nodes(page) == [] and "picked for you" in page._node_note.text()
    lanes.setChecked(True)
    assert ticked_nodes(page) == ["node1", "node2", "node3"]
    assert page._node_note.text() == "Picked for Three-lane view."
    auto.setChecked(True)  # needs only one
    assert ticked_nodes(page) == ["node1"]
    lanes.setChecked(True)
    lanes.setChecked(False)  # its nodes are not kept from others
    assert ticked_nodes(page) == [] and page._ticked == set()
    box(page, "pov-node:node3").setChecked(True)
    auto.setChecked(True)  # the one that was chosen by hand stays
    assert ticked_nodes(page) == ["node3"]


def test_picked_nodes_can_be_changed_by_hand(page) -> None:  # noqa: ANN001
    page._on_doc(doc(*nodes()))
    box(page, "threeview").setChecked(True)
    box(page, "pov-node:node2").setChecked(False)
    assert ticked_nodes(page) == ["node1", "node3"]
    assert page._node_note.text() == "Three-lane view needs 3 nodes, and 2 are ticked."
    page._on_doc(doc(*nodes()))  # the next status does not tick it again
    assert ticked_nodes(page) == ["node1", "node3"]
    box(page, f"autostream:{CHANNEL}").setChecked(True)
    box(page, "pov-node:node2").setChecked(True)
    assert "uses only 1" in page._node_note.text()


def test_nodes_that_cannot_be_used_are_not_picked(page) -> None:  # noqa: ANN001
    held_by = {"claim_id": "clm_x", "name": "Ana", "channel": "thearchiveslol2"}
    page._on_doc(doc(*nodes(node1={"held_by": held_by}, node2={"available": False})))
    box(page, f"autostream:{CHANNEL}").setChecked(True)
    assert ticked_nodes(page) == ["node3"]
    box(page, "threeview").setChecked(True)
    assert page._ticked == {"threeview", "pov-node:node3"}
    text = "Three-lane view needs 3 nodes, and 1 is ticked. Only 1 can be used now."
    assert page._node_note.text() == text
    assert "held by Ana" in box(page, "pov-node:node1").text()


def test_what_the_user_may_not_claim_says_so(page) -> None:  # noqa: ANN001
    user = page._hub.client.user
    page._hub.client.user = replace(user, scopes=("voicebots:start", "overlay:publish"))
    page._on_doc(doc(*nodes()))
    why = "(ask an admin for permission)"
    assert box(page, "threeview").text() == f"Three-lane view {why}"
    assert box(page, f"autostream:{CHANNEL}").text() == f"AutoStream {why}"
    assert not any(box(page, f"pov-node:node{n}").isEnabled() for n in (1, 2, 3))
    assert box(page, "voicebots").isEnabled() and box(page, "voicebots").text() == "VoiceBots"


def test_the_claim_tab_says_what_comes_next(qapp, page) -> None:  # noqa: ANN001
    page._on_doc(doc(*nodes()))
    assert page._next.isHidden()
    claimed = ["threeview", *(n["id"] for n in nodes())]
    page.claim_session.create(CHANNEL, claimed)
    qapp.processEvents()
    assert page._next.text() == "Claimed. Next: open the Three-lane view tab above."
    box(page, "voicebots").setChecked(True)
    assert page._next.text() == "Not saved yet: press Save changes."
    page.claim_session.change(["voicebots"], [])
    qapp.processEvents()
    assert page._next.text() == "Claimed. Next: open the VoiceBots or Three-lane view tab above."


def test_claiming_the_three_lane_view_opens_its_tab(page, fake) -> None:  # noqa: ANN001
    def press(button) -> None:  # noqa: ANN001
        from test_voicebots import wait_for  # it takes its fixtures from this file

        button.click()
        wait_for(lambda: page.worker is None)

    page._on_doc(doc(*nodes()))
    box(page, "voicebots").setChecked(True)
    press(page._claim)
    assert page.tabs.currentIndex() == 0  # only the three-lane view has steps to follow
    box(page, "threeview").setChecked(True)
    fake.fail = [HubError(409, "claimed_by_other", "taken")]
    press(page._update)
    assert page.tabs.currentIndex() == 0 and not page._note.isHidden()
    press(page._update)
    assert page.tabs.currentWidget() is page.threeview_page
    page.tabs.setCurrentIndex(0)
    box(page, "voicebots").setChecked(False)
    press(page._update)
    assert page.tabs.currentIndex() == 0  # it was held already


def test_a_held_mode_blocks_the_other_box(page) -> None:  # noqa: ANN001
    held_by = {"claim_id": "clm_x", "name": "Ana", "channel": "thearchiveslol2"}
    page._on_doc(doc({"id": "autostream:thearchiveslol2", "available": True, "held_by": held_by}))
    why = "(AutoStream is held by Ana on thearchiveslol2)"
    assert box(page, "threeview").text() == f"Three-lane view {why}"
    assert not box(page, "threeview").isEnabled()
    assert box(page, f"autostream:{CHANNEL}").isEnabled()  # another channel's is independent
    assert box(page, "voicebots").isEnabled()
    page._on_doc(doc({"id": "threeview", "available": True, "held_by": held_by}))
    assert box(page, "threeview").text() == "Three-lane view (held by Ana on thearchiveslol2)"
    why = "(Three-lane view is held by Ana on thearchiveslol2)"
    assert box(page, f"autostream:{CHANNEL}").text() == f"AutoStream {why}"
    assert not box(page, f"autostream:{CHANNEL}").isEnabled()


def test_my_own_mode_can_be_swapped(qapp, page) -> None:  # noqa: ANN001
    page.claim_session.create(CHANNEL, ["threeview"])
    qapp.processEvents()
    held_by = {"claim_id": page.claim_session.claim_id, "name": "Me", "channel": CHANNEL}
    page._on_doc(doc({"id": "threeview", "available": True, "held_by": held_by}))
    assert box(page, "threeview").isChecked() and box(page, f"autostream:{CHANNEL}").isEnabled()
    box(page, f"autostream:{CHANNEL}").setChecked(True)
    assert page._ticked == {f"autostream:{CHANNEL}"} and page._update.isEnabled()


def test_claim_update_release_and_locked_channel(qapp, page, fake) -> None:  # noqa: ANN001
    page._on_doc(doc())
    assert not page._claim.isEnabled()
    box(page, "voicebots").setChecked(True)
    assert page._claim.isEnabled()
    page.claim_session.create(CHANNEL, ["voicebots"])
    qapp.processEvents()
    assert page._claim.isHidden() and not page._release.isHidden()
    assert not page._channel.isEnabled()
    assert not page._update.isEnabled()  # nothing changed yet
    box(page, f"overlay:{CHANNEL}").setChecked(True)
    assert page._update.isEnabled()
    page.claim_session.release()
    qapp.processEvents()
    assert not page._claim.isHidden() and page._channel.isEnabled()


def test_a_renew_keeps_ticks_waiting_for_update(qapp, page, fake, clock) -> None:  # noqa: ANN001
    page.claim_session.create(CHANNEL, ["voicebots"])
    qapp.processEvents()
    overlay = f"overlay:{CHANNEL}"
    box(page, overlay).setChecked(True)
    advance(page.claim_session, clock, 30)
    qapp.processEvents()
    assert fake.renews() == 1
    assert box(page, overlay).isChecked() and page._update.isEnabled()
    page.claim_session.change([overlay], ["voicebots"])
    qapp.processEvents()
    assert not box(page, "voicebots").isChecked() and not page._update.isEnabled()


def test_conflict_message_lists_every_conflict(qapp, page, fake) -> None:  # noqa: ANN001
    conflicts = [{"resource": "voicebots", "name": "Ana", "channel": "thearchiveslol2"}]
    fake.create_error = HubError(409, "claimed_by_other", "x", {"conflicts": conflicts})
    page._done({"error": fake.create_error})
    assert page._note.text() == "VoiceBots is held by Ana on thearchiveslol2"
    assert not page._note.isHidden()


def test_lost_claim_banners(qapp, page, fake, clock) -> None:  # noqa: ANN001
    page.claim_session.create(CHANNEL, ["voicebots"])
    qapp.processEvents()
    assert page._banner.isHidden()
    fake.fail = [unreachable()] * 100
    advance(page.claim_session, clock, 30)
    qapp.processEvents()
    assert page._banner.text().startswith("Connection to the hub lost, trying again.")
    assert not page._banner.isHidden()
    advance(page.claim_session, clock, 60)
    qapp.processEvents()
    assert page._banner.text().startswith(
        "Your claim ended: the connection to the hub was lost. Open the Claim tab"
    )


def test_test_server_bar_only_on_a_test_server(qapp, hub, ring) -> None:  # noqa: ANN001
    hub.servers = [HOME, LOUNGE]
    hub_client = make_client(hub, ring)
    hub_client.sign_in(browser)
    control = ControlPage(HubSession(hub_client))
    assert control._test_bar.isHidden()
    hub_client.switch_server(LOUNGE["id"])
    control._on_hub_changed()
    assert not control._test_bar.isHidden()
    assert control._test_bar.text() == "TEST SERVER: Buda's Lounge"
    control.claim_session.close()


def test_server_choice_is_locked_while_claimed(qapp, hub, ring, fake, clock) -> None:  # noqa: ANN001
    hub.servers = [HOME, LOUNGE]
    hub_client = make_client(hub, ring)
    hub_client.sign_in(browser)
    session = HubSession(hub_client)
    control = ControlPage(session)
    control.claim_session.close()
    control.claim_session = ClaimSession(
        fake, on_change=control._claim_changed.emit, clock=clock, start_thread=False
    )  # type: ignore[arg-type]
    dialog = dialog_for(session)
    assert dialog._hub_server.isEnabled()
    control.claim_session.create(CHANNEL, ["voicebots"])
    qapp.processEvents()
    assert not dialog._hub_server.isEnabled()
    assert not dialog._hub_server_note.isHidden()
    control.claim_session.release()
    qapp.processEvents()
    assert dialog._hub_server.isEnabled()


def test_sign_out_releases_the_claim_first(qapp, page, fake) -> None:  # noqa: ANN001
    page.claim_session.create(CHANNEL, ["voicebots"])
    page._hub.sign_out()
    settle(page._hub)
    assert ("DELETE", "/claims/clm_1", None) in fake.calls
    assert page.claim_session.state == NONE
    assert not page._hub.client.signed_in


@pytest.mark.parametrize(("role", "shown"), [("caster", False), ("producer", True), ("both", True)])
def test_control_tab_follows_the_role(
    qapp, monkeypatch, window_parts, role, shown  # noqa: ANN001
) -> None:
    monkeypatch.setattr(prompt_tests.main_window, "SignInPrompt", lambda *_a: Skip())
    window = prompt_tests.first_run(monkeypatch, window_parts, role)
    try:
        tabs = window._tabs
        assert tabs.isTabVisible(tabs.indexOf(window._control_page)) is shown
        assert window._control_page._active is shown
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_a_page_may_go_away_during_a_call(qapp) -> None:  # noqa: ANN001
    # Qt ends the whole program when the object of a running thread is thrown away.
    let_go = threading.Event()
    call = HubCall(lambda: let_go.wait(5))
    call.start()
    del call
    gc.collect()
    let_go.set()
    until = time.monotonic() + 5
    while HubCall._running and time.monotonic() < until:
        qapp.processEvents()
    assert not HubCall._running


class Skip:
    def exec(self) -> int:
        return 0


def test_the_user_chooses_the_channel(page) -> None:  # noqa: ANN001
    page._channel.setCurrentIndex(-1)
    page._on_doc(doc())
    box(page, "voicebots").setChecked(True)
    box(page, "overlay:").setChecked(True)
    assert not page._claim.isEnabled()
    assert page._note.text() == "Choose the Twitch channel first."
    page._channel.setCurrentText("thearchiveslol2")
    assert page._claim.isEnabled() and page._note.isHidden()
    assert page._ticked == {"voicebots", "overlay:thearchiveslol2"}
    page._set_channels([CHANNEL, "thearchiveslol2"])  # asked again: the choice stays
    assert page._channel.currentText() == "thearchiveslol2"
    page._set_channels(["another", "server"])
    assert page._channel.currentText() == "" and "overlay:" in page._ticked


def test_a_tick_goes_when_somebody_else_takes_it(page) -> None:  # noqa: ANN001
    page._on_doc(doc())
    box(page, "voicebots").setChecked(True)
    held_by = {"claim_id": "clm_x", "name": "Ana", "channel": "thearchiveslol2"}
    page._on_doc(doc({"id": "voicebots", "held_by": held_by}))
    assert page._ticked == set() and not page._claim.isEnabled()


def test_the_hub_out_of_reach_is_tried_again(page) -> None:  # noqa: ANN001
    page._active = True
    page._hub.client.user = None  # remembered sign-in, not confirmed yet
    page._hub.error = "Could not reach the hub."
    page._on_hub_changed()
    assert page._stack.currentIndex() == 2 and page._retry.isActive()
    assert "Trying again by itself" in page._waiting.text()
    tried = []
    page._hub.resume = lambda: tried.append(1)
    page._try_hub_again()
    assert tried == [1]
    page._active = False
    page._retry.stop()


def test_a_sign_in_that_the_hub_ends_is_shown(qapp, page) -> None:  # noqa: ANN001
    page._hub.client.on_signed_out("You were signed out. Sign in again.")
    qapp.processEvents()
    assert page._sign_in_note.text() == "You were signed out. Sign in again."
