"""Servers and testers (contract §4.4): who sees and does what on which Discord server."""

from __future__ import annotations

import dataclasses
import time

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app
from app.permissions import SHARED_SCOPES, TIER_SCOPES
from conftest import FakeClock
from test_claims import create, read_event, serve
from test_service_api import audit_lines

HOME = "900000000000000001"  # The Archives
LOUNGE = "900000000000000002"
CENTRAL = "900000000000000003"
NAMES = {HOME: "The Archives", LOUNGE: "Buda's Lounge", CENTRAL: "Project Central"}
PAT = "100000000000000001"  # producer on The Archives, also in the lounge
TESS = "100000000000000002"  # in the lounge only
ADA = "100000000000000003"  # admin on The Archives, also in the lounge
OWNER = "100000000000000009"
ROLE_PRODUCER = "500000000000000001"
ROLE_ADMIN = "500000000000000002"
CH1, CH2 = "thearchiveslol", "thearchiveslol2"
TESTERS = "/hub/owner/testers"


class FakeDiscord:
    def __init__(self) -> None:
        self.down: set[str] = set()
        self.asked: list[tuple[str, str]] = []  # (server, user) member lookups
        self.members = {
            HOME: {PAT: [ROLE_PRODUCER], ADA: [ROLE_ADMIN], OWNER: []},
            # The same role ids on purpose: roles must give nothing on a test server.
            LOUNGE: {PAT: [ROLE_PRODUCER], ADA: [ROLE_ADMIN], TESS: [ROLE_ADMIN], OWNER: []},
            CENTRAL: {OWNER: []},
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.split("/")
        server = parts[parts.index("guilds") + 1]
        if server in self.down:
            return httpx.Response(500)
        if parts[-1] == server:
            return httpx.Response(200, json={"name": NAMES[server]})
        user_id = parts[-1]
        self.asked.append((server, user_id))
        roles = self.members[server].get(user_id)
        if roles is None:
            return httpx.Response(404)
        return httpx.Response(200, json={"user": {"username": f"U{user_id[-1]}"}, "roles": roles})


@pytest.fixture
def discord() -> FakeDiscord:
    return FakeDiscord()


@pytest.fixture
def real_clock() -> FakeClock:
    return FakeClock(time.time())


@pytest.fixture
def server_settings(settings):
    return dataclasses.replace(
        settings,
        discord_bot_token="bot",
        discord_guild_id=HOME,
        test_guilds=(LOUNGE, CENTRAL, HOME, LOUNGE),
        superadmins=(OWNER,),
    )


def make_app(settings, discord, **kwargs):
    return create_app(settings, discord_transport=httpx.MockTransport(discord.handler), **kwargs)


@pytest.fixture
def hub(server_settings, discord, real_clock):
    with TestClient(make_app(server_settings, discord, clock=real_clock)) as client:
        client.app.state.tiers.set_role(ROLE_PRODUCER, "producer")
        client.app.state.tiers.set_role(ROLE_ADMIN, "admin")
        yield client


class Session:
    """A signed-in LCA: refreshes, optionally onto another server."""

    def __init__(self, client, user_id: str) -> None:
        self.client = client
        self.refresh_token, _ = client.app.state.tokens.refresh_token(user_id, f"U{user_id[-1]}")
        self.user: dict = {}
        self.headers: dict[str, str] = {}

    def refresh(self, server: str | None = None):
        body = {"refresh_token": self.refresh_token}
        if server is not None:
            body["server"] = server
        resp = self.client.post("/hub/auth/refresh", json=body)
        if resp.status_code == 200:
            pair = resp.json()
            self.refresh_token, self.user = pair["refresh_token"], pair["user"]
            self.headers = {"Authorization": f"Bearer {pair['access_token']}"}
        return resp

    def on(self, server: str | None = None) -> Session:
        resp = self.refresh(server)
        assert resp.status_code == 200, resp.text
        return self


def make_tester(client, user_id: str, server: str = LOUNGE, shared: bool = False) -> None:
    owner = Session(client, OWNER).on()
    resp = client.put(
        f"{TESTERS}/{server}/{user_id}", json={"shared": shared}, headers=owner.headers
    )
    assert (resp.status_code, resp.json()) == (200, {"ok": True})


def error(resp) -> tuple[int, str]:
    return resp.status_code, resp.json()["error"]


# -- everyone else sees only The Archives ---------------------------------------------


def test_a_normal_user_sees_only_the_archives(hub, discord):
    pat = Session(hub, PAT).on()
    assert pat.user["server"] == HOME
    assert pat.user["servers"] == [{"id": HOME, "name": "The Archives"}]
    assert pat.user["superadmin"] is False
    assert {server for server, _ in discord.asked} == {HOME}  # not even looked up elsewhere
    assert error(pat.refresh(LOUNGE)) == (403, "not_permitted")
    pat.on()  # the refused switch did not cost them their sign-in
    doc = hub.get("/hub/resources", headers=pat.headers)
    assert [r["server"] for r in doc.json()["resources"] if r["id"] == "voicebots"] == [HOME]
    assert LOUNGE not in doc.text
    assert CENTRAL not in doc.text


def test_roles_and_tiers_give_nothing_on_a_test_server(hub):
    # ADA is an admin of The Archives, and holds the same role ids in the lounge.
    ada = Session(hub, ADA).on()
    assert ada.user["tier"] == "admin"
    assert [s["id"] for s in ada.user["servers"]] == [HOME]
    assert error(ada.refresh(LOUNGE)) == (403, "not_permitted")
    # TESS holds an admin role there but is nobody's tester.
    refused = Session(hub, TESS).refresh()
    assert error(refused) == (403, "gate_refused")
    assert "Lounge" not in refused.text


def test_testing_gives_nothing_on_the_archives(hub):
    make_tester(hub, TESS)
    tess = Session(hub, TESS).on()
    assert (tess.user["server"], tess.user["tier"]) == (LOUNGE, "producer")
    assert [s["id"] for s in tess.user["servers"]] == [LOUNGE]
    for server in (HOME, CENTRAL):
        assert error(tess.refresh(server)) == (403, "not_permitted")


def test_a_tester_must_be_a_member_of_that_server(hub):
    make_tester(hub, PAT, CENTRAL)
    assert [s["id"] for s in Session(hub, PAT).on().user["servers"]] == [HOME]


# -- switching --------------------------------------------------------------------------


def test_a_producer_who_tests_switches_servers(hub):
    make_tester(hub, PAT)
    pat = Session(hub, PAT).on()
    assert pat.user["server"] == HOME  # The Archives stays the default
    assert [s["name"] for s in pat.user["servers"]] == ["The Archives", "Buda's Lounge"]
    assert {"overlay:publish", "leaguestream:pov"} <= set(pat.user["scopes"])
    pat.on(LOUNGE)
    assert pat.user["server"] == LOUNGE
    assert set(pat.user["scopes"]) == set(TIER_SCOPES["producer"]) - set(SHARED_SCOPES)
    token = jwt.decode(pat.headers["Authorization"].split()[1], options={"verify_signature": False})
    assert (token["server"], token["scopes"]) == (LOUNGE, pat.user["scopes"])
    assert hub.get("/hub/me", headers=pat.headers).json()["server"] == LOUNGE
    assert pat.on().user["server"] == HOME


def test_the_owner_has_every_server(hub):
    owner = Session(hub, OWNER).on()
    assert [s["id"] for s in owner.user["servers"]] == [HOME, LOUNGE, CENTRAL]
    assert owner.user["superadmin"] is True
    assert owner.on(CENTRAL).user["tier"] == "admin"
    assert hub.get("/hub/me", headers=owner.headers).json()["superadmin"] is True


def test_a_test_server_outage_does_not_stop_the_archives(hub, discord):
    make_tester(hub, PAT)
    make_tester(hub, TESS)
    discord.down = {LOUNGE}
    pat = Session(hub, PAT).on()
    assert [s["id"] for s in pat.user["servers"]] == [HOME]
    # Unknown is not "no": a tester mid-session is told to retry, not thrown out.
    assert error(pat.refresh(LOUNGE)) == (502, "upstream_failed")
    assert error(Session(hub, TESS).refresh()) == (502, "upstream_failed")
    discord.down = set()
    pat.on(LOUNGE)


# -- claims -------------------------------------------------------------------------------


def test_each_server_has_its_own_voicebots(hub):
    make_tester(hub, TESS)
    make_tester(hub, PAT)
    pat, tess = Session(hub, PAT).on(), Session(hub, TESS).on()
    real = create(hub, pat.headers, CH1, ["voicebots"])
    test = create(hub, tess.headers, CH1, ["voicebots"])
    assert (real.status_code, test.status_code) == (201, 201)
    for made, server in ((real, HOME), (test, LOUNGE)):
        assert made.json()["claim"]["server"] == server
        token = made.json()["claim_tokens"]["voicebots"]
        assert jwt.decode(token, options={"verify_signature": False})["server"] == server

    def holder(session):
        (row,) = [
            r
            for r in hub.get("/hub/resources", headers=session.headers).json()["resources"]
            if r["id"] == "voicebots"
        ]
        return row["server"], row["held_by"]["user_id"]

    assert holder(pat) == (HOME, PAT)
    assert holder(tess) == (LOUNGE, TESS)
    # Within one server it is still one holder.
    pat.on(LOUNGE)
    assert error(create(hub, pat.headers, CH2, ["voicebots"])) == (409, "claimed_by_other")


def test_a_claim_needs_a_token_for_its_own_server(hub):
    make_tester(hub, PAT)
    pat = Session(hub, PAT).on()
    url = f"/hub/claims/{create(hub, pat.headers, CH1, ['voicebots']).json()['claim']['id']}"
    pat.on(LOUNGE)
    assert error(hub.post(f"{url}/renew", headers=pat.headers)) == (403, "not_permitted")
    changed = hub.patch(url, json={"remove": ["voicebots"]}, headers=pat.headers)
    assert error(changed) == (403, "not_permitted")
    # The same channel on another server is another claim.
    assert create(hub, pat.headers, CH1, ["voicebots"]).status_code == 201


def test_shared_resources_need_the_owners_tick(hub):
    make_tester(hub, TESS)
    overlay = [f"overlay:{CH1}"]
    tess = Session(hub, TESS).on()
    assert error(create(hub, tess.headers, CH1, overlay)) == (403, "not_permitted")
    make_tester(hub, TESS, shared=True)
    tess.on()
    assert create(hub, tess.headers, CH1, overlay).status_code == 201
    # It exists once: The Archives sees the holder and cannot take it at the same time.
    pat = Session(hub, PAT).on()
    assert error(create(hub, pat.headers, CH1, overlay)) == (409, "claimed_by_other")


@pytest.mark.parametrize("change", ["remove", "unshare"])
def test_losing_access_ends_the_claim_at_once(hub, server_settings, change):
    make_tester(hub, TESS, shared=True)
    tess = Session(hub, TESS).on()
    wanted = ["voicebots", f"overlay:{CH1}"]
    url = f"/hub/claims/{create(hub, tess.headers, CH1, wanted).json()['claim']['id']}"
    assert hub.post(f"{url}/renew", headers=tess.headers).status_code == 200
    if change == "remove":
        owner = Session(hub, OWNER).on()
        hub.delete(f"{TESTERS}/{LOUNGE}/{TESS}", headers=owner.headers)
    else:
        make_tester(hub, TESS, shared=False)
    # The old access token is still valid, and must not help.
    assert error(hub.post(f"{url}/renew", headers=tess.headers)) == (410, "claim_ended")
    assert error(create(hub, tess.headers, CH1, [f"overlay:{CH1}"])) == (403, "not_permitted")
    again = create(hub, tess.headers, CH1, ["voicebots"])
    assert again.status_code == (403 if change == "remove" else 201)
    (ended,) = [a for a in audit_lines(server_settings) if a["action"] == "claim.force_release"]
    assert (ended["actor_id"], ended["server"]) == (OWNER, LOUNGE)


def test_renew_catches_a_claim_that_slipped_past_the_removal(hub):
    make_tester(hub, TESS)
    tess = Session(hub, TESS).on()
    url = f"/hub/claims/{create(hub, tess.headers, CH1, ['voicebots']).json()['claim']['id']}"
    hub.app.state.testers.remove(LOUNGE, TESS)  # as if the claim was made just after
    assert error(hub.post(f"{url}/renew", headers=tess.headers)) == (410, "claim_ended")
    assert hub.app.state.claims.live() == []  # really ended, not rolled back


def test_unsharing_leaves_a_voicebots_claim_alone(hub):
    make_tester(hub, TESS, shared=True)
    tess = Session(hub, TESS).on()
    url = f"/hub/claims/{create(hub, tess.headers, CH1, ['voicebots']).json()['claim']['id']}"
    make_tester(hub, TESS, shared=False)
    renewed = hub.post(f"{url}/renew", headers=tess.headers)
    assert renewed.status_code == 200
    token = jwt.decode(
        renewed.json()["claim_tokens"]["voicebots"], options={"verify_signature": False}
    )
    assert "voicebots:mute" in token["scopes"]


def test_admins_of_the_archives_do_not_see_test_claims(hub):
    make_tester(hub, TESS, shared=True)
    tess, ada, owner = (Session(hub, u).on() for u in (TESS, ADA, OWNER))
    bots = create(hub, tess.headers, CH1, ["voicebots"]).json()["claim"]["id"]
    overlay = create(hub, tess.headers, CH2, [f"overlay:{CH2}"]).json()["claim"]["id"]

    def listed(session):
        resp = hub.get("/hub/admin/claims", headers=session.headers)
        return {c["id"] for c in resp.json()["claims"]}

    def force(session, claim_id):
        url = f"/hub/claims/{claim_id}/force-release"
        return hub.post(url, json={"reason": "on air"}, headers=session.headers)

    assert listed(ada) == {overlay}  # it blocks a real broadcast, so they can clear it
    assert listed(owner) == {bots, overlay}
    assert error(force(ada, bots)) == (404, "not_found")
    assert force(ada, overlay).status_code == 200
    assert force(owner, bots).status_code == 200


# -- the owner's routes ---------------------------------------------------------------------


def test_only_the_owner_may_see_or_change_testers(hub, server_settings):
    make_tester(hub, TESS, shared=True)
    before = len(audit_lines(server_settings))
    calls = [
        ("GET", TESTERS, None),
        ("PUT", f"{TESTERS}/{LOUNGE}/{PAT}", {"shared": True}),
        ("DELETE", f"{TESTERS}/{LOUNGE}/{TESS}", None),
    ]
    for method, url, body in calls:
        assert error(hub.request(method, url, json=body)) == (401, "token_missing")
        for user_id in (PAT, ADA, TESS):  # ADA has every scope there is
            headers = Session(hub, user_id).on().headers
            assert error(hub.request(method, url, json=body, headers=headers)) == (
                403,
                "not_permitted",
            )
    assert hub.app.state.testers.list(LOUNGE) == [(TESS, True)]
    actions = [a["action"] for a in audit_lines(server_settings)[before:]]
    assert set(actions) == {"auth.refresh"}


def test_owner_round_trip(hub, server_settings):
    make_tester(hub, TESS)
    make_tester(hub, TESS)  # no change, no audit line
    make_tester(hub, TESS, shared=True)
    make_tester(hub, PAT, CENTRAL)
    owner = Session(hub, OWNER).on().headers
    assert hub.get(TESTERS, headers=owner).json() == {
        "servers": [
            {
                "id": LOUNGE,
                "name": "Buda's Lounge",
                "testers": [{"id": TESS, "name": "U2", "shared": True}],
            },
            {
                "id": CENTRAL,
                "name": "Project Central",
                "testers": [{"id": PAT, "name": "", "shared": False}],  # not a member there
            },
        ]
    }
    for _ in range(2):
        assert hub.delete(f"{TESTERS}/{LOUNGE}/{TESS}", headers=owner).json() == {"ok": True}
    changes = [a for a in audit_lines(server_settings) if a["action"] == "testers.change"]
    assert [(c["actor_id"], c["server"], c["target"], c["detail"]) for c in changes] == [
        (OWNER, LOUNGE, f"user:{TESS}", "none -> tester"),
        (OWNER, LOUNGE, f"user:{TESS}", "tester -> tester+shared"),
        (OWNER, CENTRAL, f"user:{PAT}", "none -> tester"),
        (OWNER, LOUNGE, f"user:{TESS}", "tester+shared -> none"),
    ]


@pytest.mark.parametrize(
    ("path", "body", "expected"),
    [
        (f"{HOME}/{PAT}", {"shared": False}, (404, "not_found")),
        (f"900000000000000099/{PAT}", {"shared": False}, (404, "not_found")),
        (f"{LOUNGE}/pat", {"shared": False}, (400, "invalid_request")),
        (f"{LOUNGE}/{OWNER}", {"shared": False}, (400, "invalid_request")),
        (f"{LOUNGE}/{PAT}", {}, (400, "invalid_request")),
        (f"{LOUNGE}/{PAT}", {"shared": "yes"}, (400, "invalid_request")),
    ],
)
def test_bad_tester_changes(hub, path, body, expected):
    owner = Session(hub, OWNER).on().headers
    assert error(hub.put(f"{TESTERS}/{path}", json=body, headers=owner)) == expected


# -- web panels -------------------------------------------------------------------------------


@pytest.fixture
def panel(hub):
    secret = hub.app.state.services.create("svc_voicebots")

    def headers(user_id: str) -> dict[str, str]:
        return {"Authorization": f"Service svc_voicebots:{secret}", "X-On-Behalf-Of": user_id}

    return headers


def test_panel_learns_each_users_servers(hub, panel):
    make_tester(hub, TESS)
    make_tester(hub, PAT)

    def lookup(user_id):
        user = hub.get(f"/hub/svc/user/{user_id}", headers=panel(user_id)).json()
        return user["tier"], [(s["name"], s["tier"]) for s in user["servers"]]

    assert lookup(ADA) == ("admin", [("The Archives", "admin")])
    assert lookup(TESS) == ("none", [("Buda's Lounge", "producer")])
    assert lookup(PAT) == (
        "producer",
        [("The Archives", "producer"), ("Buda's Lounge", "producer")],
    )
    user = hub.get(f"/hub/svc/user/{PAT}", headers=panel(PAT)).json()
    assert not set(SHARED_SCOPES) & set(user["servers"][1]["scopes"])


def test_panel_claims_on_the_named_server(hub, panel, server_settings):
    make_tester(hub, TESS)

    def claim(user_id, **extra):
        body = {"channel": CH1, "resources": ["voicebots"], **extra}
        return hub.post("/hub/svc/claims", json=body, headers=panel(user_id))

    assert error(claim(TESS)) == (403, "not_permitted")  # The Archives by default
    assert error(claim(PAT, server=LOUNGE)) == (403, "not_permitted")
    assert claim(PAT).json()["claim"]["server"] == HOME
    made = claim(TESS, server=LOUNGE)
    assert made.json()["claim"]["server"] == LOUNGE
    url = f"/hub/svc/claims/{made.json()['claim']['id']}"
    assert hub.post(f"{url}/renew", headers=panel(TESS)).status_code == 200
    doc = hub.get("/hub/svc/resources", headers=panel(TESS)).json()
    holders = {
        r["server"]: r["held_by"] and r["held_by"]["user_id"]
        for r in doc["resources"]
        if r["id"] == "voicebots"
    }
    assert holders == {HOME: PAT, LOUNGE: TESS, CENTRAL: None}
    owner = Session(hub, OWNER).on().headers
    hub.delete(f"{TESTERS}/{LOUNGE}/{TESS}", headers=owner)
    assert error(hub.post(f"{url}/renew", headers=panel(TESS))) == (403, "not_permitted")
    assert error(hub.delete(url, headers=panel(TESS))) == (410, "claim_ended")
    renews = [a for a in audit_lines(server_settings) if a["target"].endswith("/renew")]
    assert {a["server"] for a in renews} == {LOUNGE}


# -- streams and upgrade -----------------------------------------------------------------------


def test_stream_shows_only_its_own_server(server_settings, discord):
    app = make_app(server_settings, discord)
    with serve(app) as base, httpx.Client(base_url=base, timeout=10) as client:
        client.app = app
        app.state.tiers.set_role(ROLE_PRODUCER, "producer")
        make_tester(client, TESS)
        pat, tess = Session(client, PAT).on(), Session(client, TESS).on()
        with client.stream("GET", "/hub/resources/events", headers=pat.headers) as stream:
            lines = stream.iter_lines()
            first = read_event(lines)
            assert first["resources"][0]["held_by"] is None
            assert create(client, tess.headers, CH1, ["voicebots"]).status_code == 201
            time.sleep(0.6)
            assert create(client, pat.headers, CH1, ["voicebots"]).status_code == 201
            # The tester's claim caused no event here: the next one is Pat's own.
            second = read_event(lines)
            assert second["resources"][0]["held_by"]["user_id"] == PAT
            assert LOUNGE not in str(first) + str(second)


def test_claims_without_a_server_are_dropped_on_upgrade(server_settings):
    db = Database(server_settings.db_path)
    db.open()
    db.conn.execute("DROP TABLE claim_resources")
    db.conn.execute("DROP TABLE claims")
    db.conn.execute("CREATE TABLE claims (id TEXT PRIMARY KEY, ended_at INTEGER)")
    db.conn.execute(
        "CREATE TABLE claim_resources (claim_id TEXT REFERENCES claims(id), resource TEXT)"
    )
    db.conn.execute("INSERT INTO claims VALUES('clm_old', NULL)")
    db.conn.execute("INSERT INTO claim_resources VALUES('clm_old', 'voicebots')")
    db.close()
    db.open()
    try:
        assert db.conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
        assert "server" in {r["name"] for r in db.conn.execute("PRAGMA table_info(claims)")}
    finally:
        db.close()
