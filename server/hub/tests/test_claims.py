from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import jwt
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.claims_api import OpenStreams
from app.main import create_app
from app.permissions import GRANTABLE_SCOPES, TIER_SCOPES
from conftest import FakeClock

ALICE = "100000000000000001"
BOB = "100000000000000002"
VIV = "100000000000000003"  # viewer
ADA = "100000000000000004"  # admin
CH1, CH2, CH3 = "thearchiveslol", "thearchiveslol2", "thearchiveslol3"


@pytest.fixture
def real_clock() -> FakeClock:
    return FakeClock(time.time())


@pytest.fixture
def hub(settings, real_clock):
    with TestClient(create_app(settings, clock=real_clock)) as client:
        yield client


def headers(client, user_id: str, name: str, tier: str, granted=()) -> dict[str, str]:
    scopes = (*TIER_SCOPES[tier], *granted)
    token, _ = client.app.state.tokens.access_token(user_id, name, tier, scopes)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def alice(hub):
    return headers(hub, ALICE, "Alice", "producer", GRANTABLE_SCOPES)


@pytest.fixture
def bob(hub):
    return headers(hub, BOB, "Bob", "producer", GRANTABLE_SCOPES)


def add_node(client, name: str, available: bool = True) -> None:
    db = client.app.state.db
    with db.lock:
        db.conn.execute(
            "INSERT OR REPLACE INTO nodes(name, available, updated_at) VALUES(?, ?, 0)",
            (name, int(available)),
        )


def create(client, hdrs, channel: str, resources: list[str]):
    return client.post(
        "/hub/claims", json={"channel": channel, "resources": resources}, headers=hdrs
    )


def held(client, hdrs, resource: str):
    doc = client.get("/hub/resources", headers=hdrs).json()
    (row,) = [r for r in doc["resources"] if r["id"] == resource]
    return row["held_by"]


def audit_actions(settings) -> list[str]:
    out = []
    for path in sorted(Path(settings.audit_dir).glob("audit-*.jsonl")):
        out += [json.loads(line)["action"] for line in path.read_text().splitlines()]
    return out


# -- create ----------------------------------------------------------------------


def test_create_returns_claim_and_tokens(hub, alice):
    resp = create(hub, alice, CH1, ["voicebots", "overlay:thearchiveslol"])
    assert resp.status_code == 201
    body = resp.json()
    claim = body["claim"]
    assert claim["id"].startswith("clm_")
    assert claim["channel"] == CH1
    assert claim["resources"] == ["voicebots", "overlay:thearchiveslol"]
    assert claim["expires_at"] == claim["renewed_at"] + 90
    assert set(body["claim_tokens"]) == {"voicebots", "overlay"}
    assert body["renew_every_seconds"] == 30
    assert held(hub, alice, "voicebots")["name"] == "Alice"


def test_concurrent_creates_have_one_winner(hub, alice, bob):
    results: list[httpx.Response] = []
    barrier = threading.Barrier(2)

    def go(hdrs, channel):
        barrier.wait()
        results.append(create(hub, hdrs, channel, ["voicebots"]))

    threads = [
        threading.Thread(target=go, args=(alice, CH1)),
        threading.Thread(target=go, args=(bob, CH2)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    statuses = sorted(r.status_code for r in results)
    assert statuses == [201, 409]
    loser = next(r for r in results if r.status_code == 409).json()
    winner = next(r for r in results if r.status_code == 201).json()["claim"]
    assert loser["error"] == "claimed_by_other"
    assert loser["conflicts"] == [
        {"resource": "voicebots", "name": winner["name"], "channel": winner["channel"]}
    ]
    assert winner["name"] in loser["detail"]


def test_channels_are_independent(hub, alice, bob):
    assert create(hub, alice, CH1, ["overlay:thearchiveslol"]).status_code == 201
    assert create(hub, bob, CH2, ["overlay:thearchiveslol2"]).status_code == 201
    assert create(hub, alice, CH3, ["overlay:thearchiveslol3"]).status_code == 201


def test_channel_resource_must_match_claim_channel(hub, alice):
    resp = create(hub, alice, CH1, ["overlay:thearchiveslol2"])
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_request"
    assert held(hub, alice, "overlay:thearchiveslol2") is None


def test_second_create_on_same_channel(hub, alice):
    first = create(hub, alice, CH1, ["voicebots"]).json()["claim"]
    again = create(hub, alice, CH1, ["overlay:thearchiveslol"])
    assert again.status_code == 409
    assert again.json()["error"] == "already_claimed_by_you"
    assert again.json()["claim"]["id"] == first["id"]


def test_unknown_resources_and_channels(hub, alice):
    assert create(hub, alice, "nope", ["voicebots"]).status_code == 404
    assert create(hub, alice, CH1, ["nonsense"]).status_code == 404
    assert create(hub, alice, CH1, ["voicebots:x"]).status_code == 404
    assert create(hub, alice, CH1, ["voicebots:"]).status_code == 404
    assert create(hub, alice, CH1, ["overlay:"]).status_code == 404
    assert create(hub, alice, CH1, ["pov-node:node9"]).status_code == 404
    assert create(hub, alice, CH1, []).status_code == 400


def test_scope_needed_per_resource(hub):
    viewer = headers(hub, VIV, "Viv", "viewer")
    resp = create(hub, viewer, CH1, ["voicebots"])
    assert resp.status_code == 403
    assert resp.json()["error"] == "not_permitted"
    # A viewer may still read the resource list.
    assert hub.get("/hub/resources", headers=viewer).status_code == 200


def test_resources_need_a_token(hub):
    assert hub.get("/hub/resources").json()["error"] == "token_missing"


# -- expiry ----------------------------------------------------------------------


def test_claim_free_90_seconds_after_last_renew(hub, alice, bob, real_clock, settings):
    claim = create(hub, alice, CH1, ["voicebots"]).json()["claim"]
    real_clock.advance(60)
    assert hub.post(f"/hub/claims/{claim['id']}/renew", headers=alice).status_code == 200
    real_clock.advance(89)
    assert held(hub, alice, "voicebots") is not None
    real_clock.advance(1)
    assert held(hub, alice, "voicebots") is None
    assert create(hub, bob, CH2, ["voicebots"]).status_code == 201
    assert audit_actions(settings).count("claim.expire") == 1


def test_expiry_survives_a_restart(settings, real_clock):
    with TestClient(create_app(settings, clock=real_clock)) as first:
        hdrs = headers(first, ALICE, "Alice", "producer")
        create(first, hdrs, CH1, ["voicebots"])
    real_clock.advance(89)
    with TestClient(create_app(settings, clock=real_clock)) as second:
        hdrs = headers(second, ALICE, "Alice", "producer")
        assert held(second, hdrs, "voicebots") is not None
    real_clock.advance(1)
    with TestClient(create_app(settings, clock=real_clock)) as third:
        hdrs = headers(third, ALICE, "Alice", "producer")
        assert held(third, hdrs, "voicebots") is None


def test_renew_after_expiry_is_410(hub, alice, real_clock):
    claim = create(hub, alice, CH1, ["voicebots"]).json()["claim"]
    real_clock.advance(90)
    resp = hub.post(f"/hub/claims/{claim['id']}/renew", headers=alice)
    assert resp.status_code == 410
    assert resp.json()["error"] == "claim_ended"


def test_only_holder_renews(hub, alice, bob):
    claim = create(hub, alice, CH1, ["voicebots"]).json()["claim"]
    assert hub.post(f"/hub/claims/{claim['id']}/renew", headers=bob).status_code == 403
    assert hub.post("/hub/claims/clm_nope/renew", headers=alice).status_code == 404


def test_renew_audited_first_and_every_tenth(hub, alice, settings):
    claim = create(hub, alice, CH1, ["voicebots"]).json()["claim"]
    for _ in range(20):
        hub.post(f"/hub/claims/{claim['id']}/renew", headers=alice)
    assert audit_actions(settings).count("claim.renew") == 3  # 1st, 10th, 20th


# -- change and release ----------------------------------------------------------


def test_patch_add_is_all_or_nothing(hub, alice, bob):
    create(hub, alice, CH1, ["voicebots"])
    mine = create(hub, bob, CH2, ["overlay:thearchiveslol2"]).json()["claim"]
    resp = hub.patch(
        f"/hub/claims/{mine['id']}",
        json={"add": ["autostream:thearchiveslol2", "voicebots"]},
        headers=bob,
    )
    assert resp.status_code == 409
    assert resp.json()["conflicts"][0]["resource"] == "voicebots"
    assert held(hub, bob, "autostream:thearchiveslol2") is None
    ok = hub.patch(
        f"/hub/claims/{mine['id']}",
        json={"add": ["autostream:thearchiveslol2"], "remove": ["overlay:thearchiveslol2"]},
        headers=bob,
    )
    assert ok.status_code == 200
    assert ok.json()["claim"]["resources"] == ["autostream:thearchiveslol2"]
    assert set(ok.json()["claim_tokens"]) == {"leaguestream"}
    assert held(hub, bob, "overlay:thearchiveslol2") is None


def test_patch_removing_everything_ends_the_claim(hub, alice, bob):
    claim = create(hub, alice, CH1, ["voicebots"]).json()["claim"]
    resp = hub.patch(f"/hub/claims/{claim['id']}", json={"remove": ["voicebots"]}, headers=alice)
    assert resp.status_code == 200
    assert resp.json()["claim"]["resources"] == []
    assert resp.json()["claim_tokens"] == {}
    assert hub.post(f"/hub/claims/{claim['id']}/renew", headers=alice).status_code == 410
    assert create(hub, bob, CH2, ["voicebots"]).status_code == 201


def test_release(hub, alice, bob, settings):
    claim = create(hub, alice, CH1, ["voicebots"]).json()["claim"]
    assert hub.delete(f"/hub/claims/{claim['id']}", headers=bob).status_code == 403
    assert hub.delete(f"/hub/claims/{claim['id']}", headers=alice).json() == {"ok": True}
    assert held(hub, alice, "voicebots") is None
    assert hub.delete(f"/hub/claims/{claim['id']}", headers=alice).status_code == 410
    assert "claim.release" in audit_actions(settings)


def test_force_release(hub, alice, settings):
    claim = create(hub, alice, CH1, ["voicebots"]).json()["claim"]
    url = f"/hub/claims/{claim['id']}/force-release"
    assert hub.post(url, json={"reason": "laptop died"}, headers=alice).status_code == 403
    admin = headers(hub, ADA, "Ada", "admin")
    # A token from before Ada lost the role is not enough.
    hub.app.state.gate.is_admin = lambda user_id: False
    assert hub.post(url, json={"reason": "laptop died"}, headers=admin).status_code == 403
    hub.app.state.gate.is_admin = lambda user_id: user_id == ADA
    assert hub.post(url, json={"reason": "ok"}, headers=admin).status_code == 400
    assert hub.post(url, json={"reason": "x" * 201}, headers=admin).status_code == 400
    assert hub.post(url, json={}, headers=admin).status_code == 400
    assert hub.post(url, json={"reason": "laptop died"}, headers=admin).json() == {"ok": True}
    assert hub.post(f"/hub/claims/{claim['id']}/renew", headers=alice).status_code == 410
    lines = []
    for path in Path(settings.audit_dir).glob("audit-*.jsonl"):
        lines += [json.loads(line) for line in path.read_text().splitlines()]
    forced = [line for line in lines if line["action"] == "claim.force_release"]
    assert forced[0]["detail"] == "laptop died"
    assert forced[0]["actor_id"] == ADA


def test_a_lost_grant_frees_what_needed_it(hub, alice, bob):
    claim = create(hub, alice, CH1, ["voicebots", f"autostream:{CH1}"]).json()["claim"]
    plain = headers(hub, ALICE, "Alice", "producer")
    renewed = hub.post(f"/hub/claims/{claim['id']}/renew", headers=plain)
    assert renewed.json()["claim"]["resources"] == ["voicebots"]
    assert create(hub, bob, CH1, [f"autostream:{CH1}"]).status_code == 201


def test_losing_everything_ends_the_claim(hub, alice, bob):
    claim = create(hub, alice, CH1, [f"autostream:{CH1}"]).json()["claim"]
    plain = headers(hub, ALICE, "Alice", "producer")
    answer = hub.post(f"/hub/claims/{claim['id']}/renew", headers=plain)
    assert answer.status_code == 410 and "access removed" in answer.json()["detail"]
    assert create(hub, bob, CH1, [f"autostream:{CH1}"]).status_code == 201


def test_a_user_cannot_open_streams_without_end():
    streams = OpenStreams(limit=2)
    first = streams.add(ALICE, time.monotonic() + 60)
    assert first and streams.add(ALICE, time.monotonic() - 1)  # its time is over
    assert streams.add(ALICE, time.monotonic() + 60)
    assert streams.add(ALICE, time.monotonic() + 60) is None
    assert streams.add(BOB, time.monotonic() + 60)

    async def one():
        yield "x"

    async def drain():
        return [part async for part in streams.counted(ALICE, first, one())]

    assert asyncio.run(drain()) == ["x"]
    assert streams.add(ALICE, time.monotonic() + 60)


# -- claim tokens ----------------------------------------------------------------


def test_claim_tokens_are_per_service(hub, alice, settings):
    add_node(hub, "node1")
    body = create(
        hub,
        alice,
        CH1,
        ["voicebots", "overlay:thearchiveslol", "autostream:thearchiveslol", "pov-node:node1"],
    ).json()
    jwks = hub.get("/hub/.well-known/jwks.json").json()
    expected = {
        "voicebots": ["voicebots"],
        "overlay": ["overlay:thearchiveslol"],
        "leaguestream": ["autostream:thearchiveslol", "pov-node:node1"],
    }
    assert set(body["claim_tokens"]) == set(expected)
    for service, token in body["claim_tokens"].items():
        kid = jwt.get_unverified_header(token)["kid"]
        (jwk,) = [k for k in jwks["keys"] if k["kid"] == kid]
        claims = jwt.decode(
            token, jwt.PyJWK(jwk).key, algorithms=["EdDSA"], audience=service, leeway=30
        )
        assert claims["aud"] == service
        assert claims["typ"] == "claim"
        assert claims["resources"] == expected[service]
        assert claims["scopes"]
        assert all(s.startswith(service + ":") for s in claims["scopes"])
        assert claims["exp"] - claims["iat"] == 60
        assert claims["claim_id"] == body["claim"]["id"]
        assert claims["channel"] == CH1
    vb = jwt.decode(body["claim_tokens"]["voicebots"], options={"verify_signature": False})
    assert "voicebots:admin" not in vb["scopes"]
    assert "voicebots:start" in vb["scopes"]


def test_unavailable_node_not_offered_but_kept_while_claimed(hub, alice, bob):
    add_node(hub, "node1")
    add_node(hub, "node2", available=False)
    assert create(hub, bob, CH2, ["pov-node:node2"]).status_code == 404
    create(hub, alice, CH1, ["pov-node:node1"])
    add_node(hub, "node1", available=False)
    doc = hub.get("/hub/resources", headers=alice).json()
    node1 = next(r for r in doc["resources"] if r["id"] == "pov-node:node1")
    assert node1["available"] is False
    assert node1["held_by"]["name"] == "Alice"
    assert not any(r["id"] == "pov-node:node2" for r in doc["resources"])


def test_resources_document_shape(hub, alice):
    doc = hub.get("/hub/resources", headers=alice).json()
    assert doc["channels"] == [CH1, CH2, CH3]
    assert [r["id"] for r in doc["resources"]] == [
        "voicebots",
        "overlay:thearchiveslol",
        "overlay:thearchiveslol2",
        "overlay:thearchiveslol3",
        "autostream:thearchiveslol",
        "autostream:thearchiveslol2",
        "autostream:thearchiveslol3",
        "threeview",
    ]
    assert doc["nodes_stale_since"] is None
    assert abs(doc["server_time"] - time.time()) < 5


# -- rate limit ------------------------------------------------------------------


def test_claims_rate_limit_per_user(hub, alice, bob):
    for _ in range(60):
        assert hub.post("/hub/claims/clm_x/renew", headers=alice).status_code == 404
    limited = hub.post("/hub/claims/clm_x/renew", headers=alice)
    assert limited.status_code == 429
    assert limited.json()["error"] == "rate_limited"
    assert "retry-after" in limited.headers
    assert hub.post("/hub/claims/clm_x/renew", headers=bob).status_code == 404


# -- the event stream ------------------------------------------------------------


@contextmanager
def serve(app):
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, log_level="warning", timeout_graceful_shutdown=2
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(10)


def read_event(lines) -> dict:
    event, data = None, None
    for line in lines:
        if line.startswith("event: "):
            event = line[len("event: ") :]
        elif line.startswith("data: "):
            data = line[len("data: ") :]
        elif line == "" and data is not None:
            assert event == "resources"
            return json.loads(data)
    raise AssertionError("stream ended")


def test_event_stream_sends_a_change_within_5_seconds(settings):
    app = create_app(settings)
    with serve(app) as base:
        token, _ = app.state.tokens.access_token(
            ALICE, "Alice", "producer", TIER_SCOPES["producer"]
        )
        auth = {"Authorization": f"Bearer {token}"}
        with httpx.Client(base_url=base, timeout=10) as client:
            assert client.get("/hub/resources/events").status_code == 401
            with client.stream("GET", "/hub/resources/events", headers=auth) as stream:
                assert stream.status_code == 200
                assert stream.headers["content-type"].startswith("text/event-stream")
                lines = stream.iter_lines()
                first = read_event(lines)
                assert first["resources"][0]["held_by"] is None
                started = time.monotonic()
                resp = client.post(
                    "/hub/claims", json={"channel": CH1, "resources": ["voicebots"]}, headers=auth
                )
                assert resp.status_code == 201
                second = read_event(lines)
                assert time.monotonic() - started < 5
                assert second["resources"][0]["held_by"]["name"] == "Alice"


# -- autostreams or the three-lane view, never both (contract §5.2) --------------

AUTOSTREAMS = [(ch, f"autostream:{ch}") for ch in (CH1, CH2, CH3)]
MODE_PAIRS = [
    *[(auto, (CH2, "threeview")) for auto in AUTOSTREAMS],
    *[((CH1, "threeview"), auto) for auto in AUTOSTREAMS],
    *[(auto, auto) for auto in AUTOSTREAMS],
    ((CH1, "threeview"), (CH2, "threeview")),
]


@pytest.mark.parametrize(("mine", "theirs"), MODE_PAIRS)
def test_a_held_mode_blocks_the_other(hub, alice, bob, mine, theirs):
    claim = create(hub, alice, mine[0], [mine[1]]).json()["claim"]
    expected = [{"resource": mine[1], "name": "Alice", "channel": mine[0]}]
    refused = create(hub, bob, theirs[0], [theirs[1]])
    assert (refused.status_code, refused.json()["error"]) == (409, "claimed_by_other")
    assert refused.json()["conflicts"] == expected

    other = create(hub, bob, theirs[0], ["voicebots"]).json()["claim"]
    url = f"/hub/claims/{other['id']}"
    refused = hub.patch(url, json={"add": [theirs[1]]}, headers=bob)
    assert (refused.status_code, refused.json()["conflicts"]) == (409, expected)

    hub.delete(f"/hub/claims/{claim['id']}", headers=alice)
    assert hub.patch(url, json={"add": [theirs[1]]}, headers=bob).status_code == 200


def test_autostreams_on_three_channels_at_once(hub, alice, bob):
    for who, (channel, resource) in zip((alice, bob, alice), AUTOSTREAMS, strict=True):
        assert create(hub, who, channel, [resource]).status_code == 201
    refused = create(hub, bob, CH1, ["threeview"])
    assert refused.status_code == 409
    assert {c["resource"] for c in refused.json()["conflicts"]} == {r for _, r in AUTOSTREAMS}


def test_two_modes_at_the_same_moment_have_one_winner(hub, alice, bob):
    barrier = threading.Barrier(2)
    statuses: list[int] = []

    def go(who, channel, resource):
        barrier.wait()
        statuses.append(create(hub, who, channel, [resource]).status_code)

    threads = [
        threading.Thread(target=go, args=(alice, CH1, f"autostream:{CH1}")),
        threading.Thread(target=go, args=(bob, CH2, "threeview")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(statuses) == [201, 409]


def test_two_modes_in_one_claim_are_refused(hub, alice):
    both = create(hub, alice, CH1, [f"autostream:{CH1}", "threeview"])
    assert (both.status_code, both.json()["error"]) == (400, "invalid_request")
    claim = create(hub, alice, CH1, [f"autostream:{CH1}"]).json()["claim"]
    url = f"/hub/claims/{claim['id']}"
    added = hub.patch(url, json={"add": ["threeview"]}, headers=alice)
    assert (added.status_code, added.json()["error"]) == (400, "invalid_request")
    assert held(hub, alice, "threeview") is None
    swap = {"add": ["threeview"], "remove": [f"autostream:{CH1}"]}
    swapped = hub.patch(url, json=swap, headers=alice)
    assert swapped.json()["claim"]["resources"] == ["threeview"]
    assert set(swapped.json()["claim_tokens"]) == {"leaguestream"}


def test_threeview_needs_only_the_pov_scope(hub):
    plain = headers(hub, ALICE, "Alice", "producer")
    refused = create(hub, plain, CH1, [f"autostream:{CH1}"])
    assert (refused.status_code, refused.json()["error"]) == (403, "not_permitted")
    assert create(hub, plain, CH1, ["threeview"]).status_code == 201
    assert create(hub, plain, CH2, ["threeview:x"]).status_code == 404
