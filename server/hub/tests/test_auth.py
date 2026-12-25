from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import logging
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

import manage
from app.discord_api import AUTHORIZE_URL
from app.errors import HubError
from app.main import create_app
from conftest import FakeClock

GUILD = "900000000000000001"
ALICE = "100000000000000001"  # producer by role
BOB = "100000000000000002"  # member, no mapped role
CAROL = "100000000000000003"  # not a member
ROOT = "100000000000000009"  # superadmin, member with no roles
ROLE_VIEWER = "500000000000000001"
ROLE_PRODUCER = "500000000000000002"
ROLE_ADMIN = "500000000000000003"


class FakeDiscord:
    """Discord's OAuth and member endpoints, in memory."""

    def __init__(self) -> None:
        self.codes: dict[str, tuple[str, str]] = {}  # oauth code -> (user id, name)
        self.names: dict[str, str] = {}  # user id -> name
        self.members: dict[str, list[str]] = {}  # user id -> role ids
        self.member_calls = 0
        self.fail = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail:
            return httpx.Response(500)
        path = request.url.path
        if path == "/api/v10/oauth2/token":
            form = parse_qs(request.content.decode())
            user = self.codes.pop(form["code"][0], None)
            if user is None:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "discord-at-" + user[0]})
        if path == "/api/v10/users/@me":
            user_id = request.headers["authorization"].removeprefix("Bearer discord-at-")
            return httpx.Response(200, json={"id": user_id, "username": self.names[user_id]})
        if path.startswith(f"/api/v10/guilds/{GUILD}/members/"):
            assert request.headers["authorization"] == "Bot bot-token"
            self.member_calls += 1
            user_id = path.rsplit("/", 1)[1]
            if user_id not in self.members:
                return httpx.Response(404, json={"message": "Unknown Member"})
            return httpx.Response(200, json={"roles": self.members[user_id]})
        return httpx.Response(404)

    def add_code(self, code: str, user_id: str, name: str) -> None:
        self.codes[code] = (user_id, name)
        self.names[user_id] = name


@pytest.fixture
def discord() -> FakeDiscord:
    fake = FakeDiscord()
    fake.members = {ALICE: [ROLE_PRODUCER], BOB: ["500000000000000099"], ROOT: []}
    return fake


@pytest.fixture
def auth_settings(settings):
    return dataclasses.replace(
        settings,
        discord_client_id="client-id",
        discord_client_secret="client-secret",
        discord_redirect_uri="https://lca.budaslounge.com/hub/auth/discord/callback",
        discord_bot_token="bot-token",
        discord_guild_id=GUILD,
        superadmins=(ROOT,),
    )


@pytest.fixture
def real_clock() -> FakeClock:
    # Real time, so PyJWT's own exp check agrees with the hub's.
    return FakeClock(time.time())


@pytest.fixture
def hub(auth_settings, real_clock, discord):
    app = create_app(
        auth_settings, clock=real_clock, discord_transport=httpx.MockTransport(discord.handler)
    )
    with TestClient(app) as client:
        client.app.state.tiers.set_role(ROLE_VIEWER, "viewer")
        client.app.state.tiers.set_role(ROLE_PRODUCER, "producer")
        client.app.state.tiers.set_role(ROLE_ADMIN, "admin")
        yield client


def _challenge(verifier: str) -> str:
    return (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )


def start_and_callback(hub, discord, user_id: str, name: str = "User", port: int = 5555):
    verifier = secrets.token_urlsafe(48)
    lca_state = secrets.token_urlsafe(32)
    resp = hub.get(
        "/hub/auth/start",
        params={
            "redirect_port": str(port),
            "code_challenge": _challenge(verifier),
            "code_challenge_method": "S256",
            "state": lca_state,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302
    location = resp.headers["location"]
    assert location.startswith(AUTHORIZE_URL + "?")
    query = parse_qs(urlsplit(location).query)
    assert query["scope"] == ["identify"]
    assert query["client_id"] == ["client-id"]
    discord_code = "dc-" + secrets.token_hex(8)
    discord.add_code(discord_code, user_id, name)
    callback = hub.get(
        "/hub/auth/discord/callback",
        params={"code": discord_code, "state": query["state"][0]},
        follow_redirects=False,
    )
    return callback, verifier, lca_state, discord_code


def sign_in(hub, discord, user_id: str, name: str = "User"):
    callback, verifier, lca_state, _ = start_and_callback(hub, discord, user_id, name)
    assert callback.status_code == 302, callback.text
    query = parse_qs(urlsplit(callback.headers["location"]).query)
    assert query["state"] == [lca_state]
    resp = hub.post(
        "/hub/auth/token",
        json={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "code_verifier": verifier,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def audit_lines(settings) -> list[dict]:
    lines = []
    for path in sorted(Path(settings.audit_dir).glob("audit-*.jsonl")):
        lines += [json.loads(line) for line in path.read_text().splitlines()]
    return lines


# -- the PKCE flow ---------------------------------------------------------------


def test_full_pkce_flow(hub, discord, auth_settings):
    pair = sign_in(hub, discord, ALICE, "Alice")
    assert pair["user"]["id"] == ALICE
    assert pair["user"]["name"] == "Alice"
    assert pair["user"]["tier"] == "producer"
    assert "hub:admin" not in pair["user"]["scopes"]
    assert "voicebots:admin" not in pair["user"]["scopes"]
    assert "hub:claim" in pair["user"]["scopes"]
    assert pair["refresh_token"].startswith("rt_")
    assert pair["access_expires_at"] - time.time() == pytest.approx(600, abs=5)
    assert pair["refresh_expires_at"] - time.time() == pytest.approx(14 * 86400, abs=5)

    me = hub.get("/hub/me", headers={"Authorization": f"Bearer {pair['access_token']}"})
    assert me.status_code == 200
    # The server list belongs to the token pair only (contract §3.4).
    assert [server["id"] for server in pair["user"].pop("servers")] == [GUILD]
    assert me.json() == pair["user"]

    actions = [(a["action"], a["result"]) for a in audit_lines(auth_settings)]
    assert ("auth.sign_in", "ok") in actions


def test_access_token_has_exactly_the_contract_claims(hub, discord, auth_settings):
    pair = sign_in(hub, discord, ALICE, "Alice")
    token = pair["access_token"]
    header = jwt.get_unverified_header(token)
    jwks = hub.get("/hub/.well-known/jwks.json").json()
    (jwk,) = [k for k in jwks["keys"] if k["kid"] == header["kid"]]
    claims = jwt.decode(
        token,
        jwt.PyJWK(jwk).key,
        algorithms=["EdDSA"],
        audience="voicebots",
        issuer=auth_settings.issuer,
        leeway=30,
    )
    assert set(claims) == {
        "iss", "sub", "name", "aud", "server", "tier", "scopes", "iat", "nbf", "exp", "jti", "typ",
    }  # fmt: skip
    assert claims["aud"] == ["hub", "voicebots", "overlay", "leaguestream", "media"]
    assert claims["typ"] == "access"
    assert claims["sub"] == ALICE
    assert claims["exp"] - claims["iat"] == 600
    assert claims["nbf"] == claims["iat"]
    assert len(base64.urlsafe_b64decode(claims["jti"] + "==")) == 16


def test_wrong_code_verifier_refused_and_code_spent(hub, discord):
    callback, verifier, _, _ = start_and_callback(hub, discord, ALICE)
    code = parse_qs(urlsplit(callback.headers["location"]).query)["code"][0]
    wrong = hub.post(
        "/hub/auth/token",
        json={"grant_type": "authorization_code", "code": code, "code_verifier": "x" * 64},
    )
    assert wrong.status_code == 400
    assert wrong.json()["error"] == "invalid_request"
    right = hub.post(
        "/hub/auth/token",
        json={"grant_type": "authorization_code", "code": code, "code_verifier": verifier},
    )
    assert right.status_code == 400


def test_auth_code_reused_refused(hub, discord):
    callback, verifier, _, _ = start_and_callback(hub, discord, ALICE)
    code = parse_qs(urlsplit(callback.headers["location"]).query)["code"][0]
    body = {"grant_type": "authorization_code", "code": code, "code_verifier": verifier}
    assert hub.post("/hub/auth/token", json=body).status_code == 200
    again = hub.post("/hub/auth/token", json=body)
    assert again.status_code == 400
    assert again.json()["error"] == "invalid_request"


def test_auth_code_older_than_60_seconds_refused(hub, discord, real_clock):
    callback, verifier, _, _ = start_and_callback(hub, discord, ALICE)
    code = parse_qs(urlsplit(callback.headers["location"]).query)["code"][0]
    real_clock.advance(60)
    resp = hub.post(
        "/hub/auth/token",
        json={"grant_type": "authorization_code", "code": code, "code_verifier": verifier},
    )
    assert resp.status_code == 400


@pytest.mark.parametrize("port", ["80", "1023", "65536", "0", "abc", "", "-5000", "5555.0", "٥555"])
def test_start_refuses_ports_outside_range(hub, port):
    resp = hub.get(
        "/hub/auth/start",
        params={
            "redirect_port": port,
            "code_challenge": _challenge("v" * 64),
            "code_challenge_method": "S256",
            "state": "s" * 43,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_request"
    assert "location" not in resp.headers


def test_start_refuses_plain_challenge_method(hub):
    resp = hub.get(
        "/hub/auth/start",
        params={
            "redirect_port": "5555",
            "code_challenge": _challenge("v" * 64),
            "code_challenge_method": "plain",
            "state": "s" * 43,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 400


def test_callback_redirects_only_to_loopback_callback(hub, discord):
    callback, _, lca_state, _ = start_and_callback(hub, discord, ALICE, port=1024)
    parts = urlsplit(callback.headers["location"])
    assert (parts.scheme, parts.hostname, parts.port, parts.path) == (
        "http",
        "127.0.0.1",
        1024,
        "/callback",
    )
    query = parse_qs(parts.query)
    assert set(query) == {"code", "state"}
    assert query["state"] == [lca_state]
    assert len(base64.urlsafe_b64decode(query["code"][0] + "==")) == 32


# -- the gate and tiers ----------------------------------------------------------


def test_non_member_sees_refusal_page(hub, discord, auth_settings):
    callback, *_ = start_and_callback(hub, discord, CAROL)
    assert callback.status_code == 403
    assert "location" not in callback.headers
    assert "not a member of The Archives" in callback.text
    refusals = [a for a in audit_lines(auth_settings) if a["result"] == "gate_refused"]
    assert refusals and refusals[-1]["actor_id"] == CAROL


def test_member_without_tier_sees_refusal_page(hub, discord):
    callback, *_ = start_and_callback(hub, discord, BOB)
    assert callback.status_code == 403
    assert "location" not in callback.headers
    assert "no LCA access for your roles" in callback.text


def test_superadmin_is_admin_with_no_roles(hub, discord):
    pair = sign_in(hub, discord, ROOT)
    assert pair["user"]["tier"] == "admin"
    assert "hub:admin" in pair["user"]["scopes"]
    assert "voicebots:admin" in pair["user"]["scopes"]


def test_highest_role_tier_wins(hub, discord):
    discord.members[ALICE] = [ROLE_VIEWER, ROLE_ADMIN, ROLE_PRODUCER]
    assert sign_in(hub, discord, ALICE)["user"]["tier"] == "admin"


def test_user_row_overrides_roles(hub, discord):
    discord.members[ALICE] = [ROLE_ADMIN]
    hub.app.state.tiers.set_user(ALICE, "viewer")
    pair = sign_in(hub, discord, ALICE)
    assert pair["user"]["tier"] == "viewer"
    assert sorted(pair["user"]["scopes"]) == [
        "leaguestream:view",
        "media:read",
        "overlay:view",
        "voicebots:view",
    ]


def test_discord_error_shows_page_without_redirect(hub):
    resp = hub.get(
        "/hub/auth/start",
        params={
            "redirect_port": "5555",
            "code_challenge": _challenge("v" * 64),
            "code_challenge_method": "S256",
            "state": "s" * 43,
        },
        follow_redirects=False,
    )
    state = parse_qs(urlsplit(resp.headers["location"]).query)["state"][0]
    denied = hub.get(
        "/hub/auth/discord/callback",
        params={"error": "access_denied", "state": state},
        follow_redirects=False,
    )
    assert denied.status_code == 502
    assert "location" not in denied.headers
    assert "Discord" in denied.text


def test_unknown_or_expired_state_shows_page(hub, discord, real_clock):
    unknown = hub.get(
        "/hub/auth/discord/callback", params={"code": "x", "state": "nope"}, follow_redirects=False
    )
    assert unknown.status_code == 400
    assert "location" not in unknown.headers


# -- refresh tokens --------------------------------------------------------------


def test_refresh_rotates(hub, discord):
    first = sign_in(hub, discord, ALICE)
    second = hub.post("/hub/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert second.status_code == 200
    assert second.json()["refresh_token"] != first["refresh_token"]
    third = hub.post("/hub/auth/refresh", json={"refresh_token": second.json()["refresh_token"]})
    assert third.status_code == 200


def test_reused_refresh_token_revokes_family(hub, discord, auth_settings):
    first = sign_in(hub, discord, ALICE, "Alice")
    second = hub.post("/hub/auth/refresh", json={"refresh_token": first["refresh_token"]}).json()
    second = hub.post("/hub/auth/refresh", json={"refresh_token": second["refresh_token"]}).json()
    reuse = hub.post("/hub/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert reuse.status_code == 401
    assert reuse.json()["error"] == "token_invalid"
    # The newest token of the family is dead too.
    after = hub.post("/hub/auth/refresh", json={"refresh_token": second["refresh_token"]})
    assert after.status_code == 401
    reuse_rows = [a for a in audit_lines(auth_settings) if a["action"] == "token.reuse_detected"]
    assert len(reuse_rows) == 1
    assert reuse_rows[0]["actor_id"] == ALICE


def refresh(hub, pair):
    return hub.post("/hub/auth/refresh", json={"refresh_token": pair["refresh_token"]})


def test_a_lost_answer_does_not_sign_out(hub, discord, real_clock):
    first = sign_in(hub, discord, ALICE)
    lost = refresh(hub, first).json()
    real_clock.advance(30)
    lost_too = refresh(hub, first).json()
    real_clock.advance(29)
    got = refresh(hub, first)
    assert got.status_code == 200
    assert refresh(hub, got.json()).status_code == 200
    # Whoever turns up with an answer that was replaced ends the sign-in for everybody.
    for pair in (lost, lost_too, got.json()):
        assert refresh(hub, pair).status_code == 401


def test_a_rotated_token_is_dead_after_a_minute(hub, discord, real_clock):
    first = sign_in(hub, discord, ALICE)
    second = refresh(hub, first).json()
    real_clock.advance(61)
    assert refresh(hub, first).status_code == 401
    assert refresh(hub, second).status_code == 401


def test_sign_out_wins_over_a_refresh_under_way(hub, discord):
    first = sign_in(hub, discord, ALICE)
    tokens = hub.app.state.tokens
    row = tokens.check_refresh(first["refresh_token"])
    tokens.revoke_family(row.family_id)
    with pytest.raises(HubError):
        tokens.pair(ALICE, "Alice", "producer", (), replaces=first["refresh_token"])


def test_refresh_reruns_the_gate(hub, discord, real_clock):
    pair = sign_in(hub, discord, ALICE)
    discord.members[ALICE] = []
    real_clock.advance(61)  # past the 60 s member cache
    resp = hub.post("/hub/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert resp.status_code == 403
    assert resp.json()["error"] == "gate_refused"


def test_gate_result_is_cached_for_60_seconds(hub, discord, real_clock):
    pair = sign_in(hub, discord, ALICE)
    calls = discord.member_calls
    pair = hub.post("/hub/auth/refresh", json={"refresh_token": pair["refresh_token"]}).json()
    assert discord.member_calls == calls
    real_clock.advance(60)
    hub.post("/hub/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert discord.member_calls == calls + 1


def test_an_hour_without_discord_signs_nobody_out(hub, discord, real_clock):
    pair = sign_in(hub, discord, ALICE)
    discord.fail = True
    for minutes in (2, 30, 59):
        real_clock.now += minutes * 60 - (real_clock.now - pair.setdefault("t0", real_clock.now))
        answer = refresh(hub, pair)
        assert answer.status_code == 200
        pair = {**answer.json(), "t0": pair["t0"]}
    # What the hub itself knows still counts at once.
    hub.app.state.tiers.clear_role(ROLE_PRODUCER)
    assert refresh(hub, pair).status_code == 403


def test_discord_down_on_refresh_is_upstream_failed(hub, discord, real_clock):
    pair = sign_in(hub, discord, ALICE)
    real_clock.advance(3601)
    discord.fail = True
    resp = hub.post("/hub/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert resp.status_code == 502
    assert resp.json()["error"] == "upstream_failed"


def test_refused_refresh_leaves_the_token_usable(hub, discord, real_clock, auth_settings):
    pair = sign_in(hub, discord, ALICE)
    real_clock.advance(3601)
    discord.fail = True
    down = hub.post("/hub/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert down.status_code == 502
    discord.fail = False
    discord.members[ALICE] = []
    gone = hub.post("/hub/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert gone.status_code == 403
    # The role comes back after the member cache expires: the same token still works.
    discord.members[ALICE] = [ROLE_PRODUCER]
    real_clock.advance(61)
    retry = hub.post("/hub/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert retry.status_code == 200
    assert not any(a["action"] == "token.reuse_detected" for a in audit_lines(auth_settings))


def test_discord_error_value_is_escaped_in_the_log(hub, caplog):
    caplog.set_level(logging.INFO)
    resp = hub.get(
        "/hub/auth/start",
        params={
            "redirect_port": "5555",
            "code_challenge": _challenge("v" * 64),
            "code_challenge_method": "S256",
            "state": "s" * 43,
        },
        follow_redirects=False,
    )
    state = parse_qs(urlsplit(resp.headers["location"]).query)["state"][0]
    hub.get(
        "/hub/auth/discord/callback",
        params={"error": "x\nFAKE LINE", "state": state},
        follow_redirects=False,
    )
    messages = [r.getMessage() for r in caplog.records if r.name == "lca.hub"]
    assert any("FAKE LINE" in m for m in messages)
    assert not any("\n" in m for m in messages)


def test_expired_refresh_token_refused(hub, discord, real_clock):
    pair = sign_in(hub, discord, ALICE)
    real_clock.advance(14 * 86400)
    resp = hub.post("/hub/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert resp.status_code == 401


def test_revoke_signs_out_the_family_and_always_200(hub, discord, auth_settings):
    pair = sign_in(hub, discord, ALICE)
    assert hub.post("/hub/auth/revoke", json={"refresh_token": "rt_unknown"}).json() == {"ok": True}
    resp = hub.post("/hub/auth/revoke", json={"refresh_token": pair["refresh_token"]})
    assert resp.status_code == 200
    again = hub.post("/hub/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert again.status_code == 401
    assert any(a["action"] == "auth.revoke" for a in audit_lines(auth_settings))


# -- /hub/me ---------------------------------------------------------------------


def test_me_needs_a_valid_access_token(hub, discord, real_clock):
    assert hub.get("/hub/me").json()["error"] == "token_missing"
    bad = hub.get("/hub/me", headers={"Authorization": "Bearer not.a.jwt"})
    assert (bad.status_code, bad.json()["error"]) == (401, "token_invalid")
    pair = sign_in(hub, discord, ALICE)
    real_clock.advance(600 + 31)
    expired = hub.get("/hub/me", headers={"Authorization": f"Bearer {pair['access_token']}"})
    assert (expired.status_code, expired.json()["error"]) == (401, "token_invalid")


# -- rate limit ------------------------------------------------------------------


def test_auth_rate_limit(hub, real_clock):
    for _ in range(10):
        assert hub.post("/hub/auth/revoke", json={"refresh_token": "rt_x"}).status_code == 200
    limited = hub.post("/hub/auth/revoke", json={"refresh_token": "rt_x"})
    assert limited.status_code == 429
    assert limited.json()["error"] == "rate_limited"
    assert 1 <= int(limited.headers["retry-after"]) <= 60
    # Another client IP (the last X-Forwarded-For entry, added by Apache) has its own budget.
    other = hub.post(
        "/hub/auth/revoke",
        json={"refresh_token": "rt_x"},
        headers={"X-Forwarded-For": "10.0.0.1, 203.0.113.7"},
    )
    assert other.status_code == 200
    # CF-Connecting-IP wins over X-Forwarded-For.
    for _ in range(9):
        hub.post(
            "/hub/auth/revoke",
            json={"refresh_token": "rt_x"},
            headers={"CF-Connecting-IP": "198.51.100.1", "X-Forwarded-For": "203.0.113.7"},
        )
    assert (
        hub.post(
            "/hub/auth/revoke",
            json={"refresh_token": "rt_x"},
            headers={"CF-Connecting-IP": "198.51.100.1"},
        ).status_code
        == 200
    )
    real_clock.advance(60)
    assert hub.post("/hub/auth/revoke", json={"refresh_token": "rt_x"}).status_code == 200
    # Other routes are not limited.
    assert hub.get("/hub/health").status_code == 200


def test_forged_forwarded_for_does_not_escape_the_limit(hub):
    # Apache appends the real address last; a client can only write the earlier entries.
    for n in range(10):
        resp = hub.post(
            "/hub/auth/revoke",
            json={"refresh_token": "rt_x"},
            headers={"X-Forwarded-For": f"10.9.9.{n}, 203.0.113.50"},
        )
        assert resp.status_code == 200
    forged = hub.post(
        "/hub/auth/revoke",
        json={"refresh_token": "rt_x"},
        headers={"X-Forwarded-For": "10.9.9.99, 203.0.113.50"},
    )
    assert forged.status_code == 429


# -- no secrets in logs ----------------------------------------------------------


def test_no_token_or_code_in_any_log_record(hub, discord, auth_settings, caplog, real_clock):
    caplog.set_level(logging.DEBUG)
    callback, verifier, _, discord_code = start_and_callback(hub, discord, ALICE)
    code = parse_qs(urlsplit(callback.headers["location"]).query)["code"][0]
    pair = hub.post(
        "/hub/auth/token",
        json={"grant_type": "authorization_code", "code": code, "code_verifier": verifier},
    ).json()
    pair2 = hub.post("/hub/auth/refresh", json={"refresh_token": pair["refresh_token"]}).json()
    hub.post("/hub/auth/refresh", json={"refresh_token": pair["refresh_token"]})  # reuse
    real_clock.advance(61)
    discord.fail = True
    hub.post("/hub/auth/refresh", json={"refresh_token": pair2["refresh_token"]})
    secrets_seen = [
        code,
        verifier,
        discord_code,
        "discord-at-" + ALICE,
        "client-secret",
        "bot-token",
        pair["access_token"],
        pair["refresh_token"],
        pair2["access_token"],
        pair2["refresh_token"],
    ]
    # The test client's own request lines are not the hub's logs.
    hub_records = [
        r
        for r in caplog.records
        if not r.getMessage().startswith("HTTP Request: GET http://testserver")
        and not r.getMessage().startswith("HTTP Request: POST http://testserver")
    ]
    assert hub_records, "expected some log records"
    for record in hub_records:
        text = record.getMessage() + (record.exc_text or "")
        for secret in secrets_seen:
            assert secret not in text, record.name
    audit_text = "".join(json.dumps(a) for a in audit_lines(auth_settings))
    for secret in secrets_seen:
        assert secret not in audit_text


# -- CLI ---------------------------------------------------------------------------


def test_cli_tier_changes_are_audited(auth_settings, capsys):
    assert manage.main(["tier-set", "--role", ROLE_VIEWER, "producer"], settings=auth_settings) == 0
    assert manage.main(["tier-set", "--user", ALICE, "admin"], settings=auth_settings) == 0
    assert manage.main(["tier-clear", "--user", ALICE], settings=auth_settings) == 0
    assert manage.main(["tier-list"], settings=auth_settings) == 0
    out = capsys.readouterr().out
    assert f"role {ROLE_VIEWER}: producer" in out
    assert f"superadmin {ROOT}: admin" in out
    changes = [a for a in audit_lines(auth_settings) if a["action"] == "permissions.change"]
    assert [(c["target"], c["detail"], c["via"]) for c in changes] == [
        (f"role:{ROLE_VIEWER}", "unset -> producer", "cli"),
        (f"user:{ALICE}", "unset -> admin", "cli"),
        (f"user:{ALICE}", "admin -> unset", "cli"),
    ]


def test_cli_refuses_bad_tier_and_id(auth_settings):
    with pytest.raises(SystemExit):
        manage.main(["tier-set", "--role", ROLE_VIEWER, "god"], settings=auth_settings)
    with pytest.raises(SystemExit):
        manage.main(["tier-set", "--role", "abc", "viewer"], settings=auth_settings)
