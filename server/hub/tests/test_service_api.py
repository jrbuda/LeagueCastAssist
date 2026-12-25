from __future__ import annotations

import dataclasses
import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import manage
from app.main import create_app
from app.permissions import TIER_SCOPES
from conftest import FakeClock
from test_claims import read_event, serve

GUILD = "900000000000000001"
ALICE = "100000000000000001"
BOB = "100000000000000002"
STRANGER = "100000000000000003"
VIV = "100000000000000004"
ROLE_PRODUCER = "500000000000000002"
ROLE_VIEWER = "500000000000000001"
CH1, CH2 = "thearchiveslol", "thearchiveslol2"


class FakeMembers:
    def __init__(self) -> None:
        self.fail = False
        self.calls = 0
        self.members = {
            ALICE: ("Alice", [ROLE_PRODUCER]),
            BOB: ("Bob", [ROLE_PRODUCER]),
            VIV: ("Viv", [ROLE_VIEWER]),
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.fail:
            return httpx.Response(500)
        if request.url.path.endswith(f"/guilds/{GUILD}"):
            return httpx.Response(200, json={"name": "The Archives"})
        found = self.members.get(request.url.path.rsplit("/", 1)[1])
        if found is None:
            return httpx.Response(404)
        return httpx.Response(200, json={"user": {"username": found[0]}, "roles": found[1]})


@pytest.fixture
def members() -> FakeMembers:
    return FakeMembers()


@pytest.fixture
def svc_settings(settings):
    return dataclasses.replace(settings, discord_bot_token="bot", discord_guild_id=GUILD)


@pytest.fixture
def real_clock() -> FakeClock:
    return FakeClock(time.time())


def make_app(settings, members, **kwargs):
    return create_app(settings, discord_transport=httpx.MockTransport(members.handler), **kwargs)


@pytest.fixture
def hub(svc_settings, members, real_clock):
    with TestClient(make_app(svc_settings, members, clock=real_clock)) as client:
        client.app.state.tiers.set_role(ROLE_PRODUCER, "producer")
        client.app.state.tiers.set_role(ROLE_VIEWER, "viewer")
        yield client


@pytest.fixture
def secret(hub) -> str:
    return hub.app.state.services.create("svc_voicebots")


def svc(secret: str, user_id: str | None = ALICE, service: str = "svc_voicebots") -> dict[str, str]:
    headers = {"Authorization": f"Service {service}:{secret}"}
    if user_id is not None:
        headers["X-On-Behalf-Of"] = user_id
    return headers


def lca(client, user_id: str, name: str) -> dict[str, str]:
    token, _ = client.app.state.tokens.access_token(
        user_id, name, "producer", TIER_SCOPES["producer"]
    )
    return {"Authorization": f"Bearer {token}"}


def claim(client, headers, channel=CH1, resources=("voicebots",), base="/hub/svc"):
    return client.post(
        f"{base}/claims", json={"channel": channel, "resources": list(resources)}, headers=headers
    )


def audit_lines(settings) -> list[dict]:
    lines = []
    for path in sorted(Path(settings.audit_dir).glob("audit-*.jsonl")):
        lines += [json.loads(line) for line in path.read_text().splitlines()]
    return lines


@pytest.mark.parametrize(
    "value",
    [
        None,
        "Service svc_voicebots:wrong",
        "Service svc_voicebots",
        "Service svc_leaguestream:x",
        "Bearer x",
        "Service",
    ],
)
def test_bad_credentials_are_401(hub, secret, value):
    headers = {"X-On-Behalf-Of": ALICE}
    if value:
        headers["Authorization"] = value
    for resp in (hub.get("/hub/svc/resources", headers=headers), claim(hub, headers)):
        assert (resp.status_code, resp.json()["error"]) == (401, "token_invalid")


def test_disabled_service_is_401_and_can_be_recreated(hub, secret):
    services = hub.app.state.services
    assert hub.get("/hub/svc/resources", headers=svc(secret)).status_code == 200
    services.disable("svc_voicebots")
    assert hub.get("/hub/svc/resources", headers=svc(secret)).status_code == 401
    fresh = services.create("svc_voicebots")
    assert hub.get("/hub/svc/resources", headers=svc(secret)).status_code == 401
    assert hub.get("/hub/svc/resources", headers=svc(fresh)).status_code == 200


def test_cli_prints_the_secret_once_and_stores_only_the_hash(svc_settings, members, capsys):
    assert manage.main(["service-create", "svc_leaguestream"], settings=svc_settings) == 0
    secret = capsys.readouterr().out.splitlines()[-1]
    assert len(secret) == 43
    with TestClient(make_app(svc_settings, members)) as client:
        headers = svc(secret, service="svc_leaguestream")
        assert client.get("/hub/svc/resources", headers=headers).status_code == 200
        dump = "\n".join(client.app.state.db.conn.iterdump())
    assert "svc_leaguestream" in dump
    assert secret not in dump
    assert secret not in json.dumps(audit_lines(svc_settings))
    assert secret not in (Path(svc_settings.log_dir) / "hub.log").read_text()
    # An active credential is not replaced by accident.
    assert manage.main(["service-create", "svc_leaguestream"], settings=svc_settings) == 1
    assert manage.main(["service-disable", "svc_leaguestream"], settings=svc_settings) == 0
    assert manage.main(["service-disable", "svc_leaguestream"], settings=svc_settings) == 1
    with pytest.raises(SystemExit):
        manage.main(["service-create", "svc_other"], settings=svc_settings)


def test_on_behalf_of_is_needed_except_for_resources(hub, secret):
    headers = svc(secret, None)
    assert hub.get("/hub/svc/resources", headers=headers).status_code == 200
    calls = [
        hub.get(f"/hub/svc/user/{ALICE}", headers=headers),
        claim(hub, headers),
        hub.post("/hub/svc/claims/clm_x/renew", headers=headers),
        hub.patch("/hub/svc/claims/clm_x", json={}, headers=headers),
        hub.delete("/hub/svc/claims/clm_x", headers=headers),
        claim(hub, svc(secret, "not-an-id")),
    ]
    for resp in calls:
        assert (resp.status_code, resp.json()["error"]) == (400, "invalid_request")


def test_user_endpoint(hub, secret, members):
    alice = hub.get(f"/hub/svc/user/{ALICE}", headers=svc(secret)).json()
    assert alice == {
        "id": ALICE,
        "name": "Alice",
        "tier": "producer",
        "scopes": list(TIER_SCOPES["producer"]),
        "servers": [
            {
                "id": GUILD,
                "name": "The Archives",
                "tier": "producer",
                "scopes": list(TIER_SCOPES["producer"]),
            }
        ],
    }
    calls = members.calls
    hub.get(f"/hub/svc/user/{ALICE}", headers=svc(secret))
    assert members.calls == calls  # the 60 s cache
    resp = hub.get(f"/hub/svc/user/{STRANGER}", headers=svc(secret, STRANGER))
    assert resp.status_code == 200
    assert (resp.json()["tier"], resp.json()["scopes"]) == ("none", [])
    members.fail = True
    down = hub.get(f"/hub/svc/user/{BOB}", headers=svc(secret, BOB))
    assert (down.status_code, down.json()["error"]) == (502, "upstream_failed")


def test_claim_without_permission(hub, secret):
    for user_id in (STRANGER, VIV):
        resp = claim(hub, svc(secret, user_id))
        assert (resp.status_code, resp.json()["error"]) == (403, "not_permitted")


def test_web_and_lca_claims_block_each_other(hub, secret):
    web = claim(hub, svc(secret, ALICE))
    assert web.status_code == 201
    assert "claim_tokens" not in web.json()
    bob = lca(hub, BOB, "Bob")
    blocked = claim(hub, bob, CH2, base="/hub")
    assert (blocked.status_code, blocked.json()["error"]) == (409, "claimed_by_other")
    assert blocked.json()["conflicts"][0]["name"] == "Alice"
    doc = hub.get("/hub/resources", headers=bob).json()
    assert doc["resources"][0]["held_by"]["via"] == "svc_voicebots"

    claim_id = web.json()["claim"]["id"]
    assert hub.delete(f"/hub/svc/claims/{claim_id}", headers=svc(secret)).json() == {"ok": True}
    assert claim(hub, bob, CH2, base="/hub").status_code == 201
    assert claim(hub, svc(secret, ALICE)).status_code == 409
    doc = hub.get("/hub/svc/resources", headers=svc(secret, None)).json()
    assert doc["resources"][0]["held_by"]["via"] == "lca"


def test_only_the_holder_may_renew_change_or_release(hub, secret):
    claim_id = claim(hub, svc(secret, ALICE)).json()["claim"]["id"]
    url = f"/hub/svc/claims/{claim_id}"
    bob = svc(secret, BOB)
    assert hub.post(f"{url}/renew", headers=bob).status_code == 403
    assert hub.patch(url, json={"remove": ["voicebots"]}, headers=bob).status_code == 403
    assert hub.delete(url, headers=bob).status_code == 403
    alice = svc(secret, ALICE)
    renewed = hub.post(f"{url}/renew", headers=alice)
    assert renewed.status_code == 200
    assert "claim_tokens" not in renewed.json()
    changed = hub.patch(url, json={"add": [f"overlay:{CH1}"]}, headers=alice)
    assert changed.json()["claim"]["resources"] == ["voicebots", f"overlay:{CH1}"]


def test_release_works_while_discord_is_down(hub, secret, members, real_clock):
    claim_id = claim(hub, svc(secret, ALICE)).json()["claim"]["id"]
    real_clock.advance(61)
    members.fail = True
    url = f"/hub/svc/claims/{claim_id}"
    # Discord's trouble does not end a show that is running, but nothing new starts.
    assert hub.post(f"{url}/renew", headers=svc(secret)).status_code == 200
    assert hub.patch(url, json={"add": []}, headers=svc(secret)).status_code == 502
    assert claim(hub, svc(secret, BOB), channel=CH2).status_code == 502
    assert hub.delete(url, headers=svc(secret)).status_code == 200


def test_a_web_user_can_say_the_nodes_are_still_needed(hub, secret):
    claim_id = claim(hub, svc(secret, ALICE)).json()["claim"]["id"]
    hub.app.state.claims.answer_by[claim_id] = 1
    url = f"/hub/svc/claims/{claim_id}/still-here"
    assert hub.post(url, headers=svc(secret, BOB)).status_code == 403
    answer = hub.post(url, headers=svc(secret, ALICE))
    assert answer.status_code == 200 and answer.json()["claim"].get("answer_by") is None
    assert claim_id not in hub.app.state.claims.answer_by


def test_every_call_is_audited(hub, secret, svc_settings):
    headers = svc(secret, ALICE)
    hub.get("/hub/svc/resources", headers=svc(secret, None))
    claim_id = claim(hub, headers).json()["claim"]["id"]
    hub.post(f"/hub/svc/claims/{claim_id}/renew", headers=svc(secret, BOB))
    hub.post("/hub/svc/claims", json={}, headers=headers)
    lines = audit_lines(svc_settings)
    calls = [a for a in lines if a["action"] == "svc.request"]
    assert [(c["target"], c["actor_id"], c["result"]) for c in calls] == [
        ("GET /hub/svc/resources", "", "ok"),
        ("POST /hub/svc/claims", ALICE, "ok"),
        (f"POST /hub/svc/claims/{claim_id}/renew", BOB, "not_permitted"),
        ("POST /hub/svc/claims", ALICE, "invalid_request"),
    ]
    assert {c["via"] for c in calls} == {"svc_voicebots"}
    (created,) = [a for a in lines if a["action"] == "claim.create"]
    assert (created["via"], created["actor_name"]) == ("svc_voicebots", "Alice")
    assert secret not in json.dumps(lines)


def test_rate_limit_per_service(hub, secret):
    other = hub.app.state.services.create("svc_leaguestream")
    for _ in range(600):
        assert hub.get("/hub/svc/resources", headers=svc(secret, None)).status_code == 200
    limited = hub.get("/hub/svc/resources", headers=svc(secret, None))
    assert (limited.status_code, limited.json()["error"]) == (429, "rate_limited")
    headers = svc(other, None, "svc_leaguestream")
    assert hub.get("/hub/svc/resources", headers=headers).status_code == 200


def test_event_stream(svc_settings, members):
    app = make_app(svc_settings, members)
    with serve(app) as base, httpx.Client(base_url=base, timeout=10) as client:
        assert client.get("/hub/svc/resources/events").status_code == 401
        app.state.tiers.set_role(ROLE_PRODUCER, "producer")
        secret = app.state.services.create("svc_voicebots")
        with client.stream("GET", "/hub/svc/resources/events", headers=svc(secret, None)) as stream:
            lines = stream.iter_lines()
            assert read_event(lines)["resources"][0]["held_by"] is None
            assert claim(client, svc(secret)).status_code == 201
            assert read_event(lines)["resources"][0]["held_by"]["name"] == "Alice"
            # Nothing changes now, yet a panel must keep hearing from the hub: it refuses
            # to act on a copy older than 5 s.
            for _ in range(2):
                started = time.monotonic()
                read_event(lines)
                assert time.monotonic() - started < 4
