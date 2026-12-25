from __future__ import annotations

import dataclasses
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

import manage
from app.db import Database
from app.main import create_app
from app.permissions import TIER_SCOPES
from app.tiers import TierStore
from conftest import FakeClock
from test_service_api import audit_lines

GUILD = "900000000000000001"
OTHER_GUILD = "900000000000000002"
ALICE = "100000000000000001"
BOB = "100000000000000002"
GONE = "100000000000000003"
ROOT = "100000000000000009"
ROLE_A = "500000000000000001"
ROLE_B = "500000000000000002"
ROLE_C = "500000000000000003"
TIERS_URL = "/hub/admin/tiers"


class FakeGuild:
    def __init__(self) -> None:
        self.fail = False
        self.calls: list[str] = []
        self.members = {ALICE: ("Alice", [ROLE_A]), BOB: ("Bob", [])}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(path)
        assert request.headers["authorization"] == "Bot bot"
        if self.fail:
            return httpx.Response(500)
        if path.endswith(f"/guilds/{GUILD}/roles"):
            return httpx.Response(
                200,
                json=[
                    {"id": GUILD, "name": "@everyone", "position": 0},
                    {"id": ROLE_A, "name": "Caster", "position": 1},
                    {"id": ROLE_B, "name": "Producer", "position": 2},
                ],
            )
        found = self.members.get(path.rsplit("/", 1)[1])
        if found is None:
            return httpx.Response(404)
        return httpx.Response(200, json={"user": {"username": found[0]}, "roles": found[1]})


@pytest.fixture
def guild() -> FakeGuild:
    return FakeGuild()


@pytest.fixture
def real_clock() -> FakeClock:
    return FakeClock(time.time())


@pytest.fixture
def admin_settings(settings):
    return dataclasses.replace(
        settings, discord_bot_token="bot", discord_guild_id=GUILD, superadmins=(ROOT,)
    )


@pytest.fixture
def hub(admin_settings, guild, real_clock):
    app = create_app(
        admin_settings, clock=real_clock, discord_transport=httpx.MockTransport(guild.handler)
    )
    with TestClient(app) as client:
        yield client


def as_tier(client, tier: str, user_id: str = ROOT, name: str = "Root") -> dict[str, str]:
    token, _ = client.app.state.tokens.access_token(user_id, name, tier, TIER_SCOPES[tier])
    return {"Authorization": f"Bearer {token}"}


def changes(settings, guild=GUILD) -> list[tuple[str, str, str, str]]:
    """Tier changes; every one must name the guild it was made for."""
    return [
        (a["actor_id"], a["via"], a["target"], a["detail"])
        for a in audit_lines(settings)
        if a["action"] == "permissions.change" and a["server"] == guild
    ]


ROUTES = [
    ("GET", TIERS_URL),
    ("PUT", f"{TIERS_URL}/roles/{ROLE_A}"),
    ("DELETE", f"{TIERS_URL}/roles/{ROLE_A}"),
    ("PUT", f"{TIERS_URL}/users/{BOB}"),
    ("DELETE", f"{TIERS_URL}/users/{BOB}"),
    ("PUT", f"/hub/admin/grants/roles/{ROLE_A}"),
    ("PUT", f"/hub/admin/grants/users/{BOB}"),
    ("GET", "/hub/admin/roles"),
    ("GET", "/hub/admin/claims"),
]


def test_every_admin_route_is_listed(hub):
    found = {
        (method.upper(), path)
        for path, methods in hub.app.openapi()["paths"].items()
        if path.startswith("/hub/admin")
        for method in methods
    }
    listed = {(m, p.replace(ROLE_A, "{role_id}").replace(BOB, "{user_id}")) for m, p in ROUTES}
    assert found == listed


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_non_admin_is_refused(hub, admin_settings, method, path):
    body = {"tier": "admin"} if method == "PUT" else None
    resp = hub.request(method, path, json=body)
    assert (resp.status_code, resp.json()["error"]) == (401, "token_missing")
    for tier in ("viewer", "producer"):
        resp = hub.request(method, path, json=body, headers=as_tier(hub, tier))
        assert (resp.status_code, resp.json()["error"]) == (403, "not_permitted")
    assert changes(admin_settings) == []


def test_a_removed_admin_cannot_make_themselves_admin(hub, guild, real_clock):
    hub.app.state.tiers.set_role(ROLE_A, "admin")
    alice = as_tier(hub, "admin", ALICE, "Alice")
    url, body = f"{TIERS_URL}/users/{ALICE}", {"tier": "admin"}
    assert hub.put(url, json=body, headers=alice).status_code == 200
    assert hub.delete(url, headers=alice).status_code == 200
    guild.members[ALICE] = ("Alice", [])
    real_clock.advance(61)
    assert hub.put(url, json=body, headers=alice).status_code == 403


def test_round_trip(hub, admin_settings):
    admin = as_tier(hub, "admin")
    for path, tier in ((f"roles/{ROLE_A}", "viewer"), (f"users/{BOB}", "producer")):
        resp = hub.put(f"{TIERS_URL}/{path}", json={"tier": tier}, headers=admin)
        assert (resp.status_code, resp.json()) == (200, {"ok": True})
    hub.put(f"{TIERS_URL}/users/{GONE}", json={"tier": "none"}, headers=admin)
    hub.put(f"{TIERS_URL}/roles/{ROLE_A}", json={"tier": "admin"}, headers=admin)
    hub.put(f"{TIERS_URL}/roles/{ROLE_A}", json={"tier": "admin"}, headers=admin)  # no change
    assert hub.get(TIERS_URL, headers=admin).json() == {
        "roles": [{"id": ROLE_A, "name": "Caster", "tier": "admin"}],
        "users": [
            {"id": BOB, "name": "Bob", "tier": "producer"},
            {"id": GONE, "name": "", "tier": "none"},
        ],
        "superadmins": [ROOT],
        "grants": {"roles": [], "users": []},
    }
    for path in (f"roles/{ROLE_A}", f"users/{BOB}", f"users/{GONE}", f"users/{BOB}"):
        assert hub.delete(f"{TIERS_URL}/{path}", headers=admin).status_code == 200
    empty = hub.get(TIERS_URL, headers=admin).json()
    assert (empty["roles"], empty["users"]) == ([], [])
    assert changes(admin_settings) == [
        (ROOT, "lca", f"role:{ROLE_A}", "unset -> viewer"),
        (ROOT, "lca", f"user:{BOB}", "unset -> producer"),
        (ROOT, "lca", f"user:{GONE}", "unset -> none"),
        (ROOT, "lca", f"role:{ROLE_A}", "viewer -> admin"),
        (ROOT, "lca", f"role:{ROLE_A}", "admin -> unset"),
        (ROOT, "lca", f"user:{BOB}", "producer -> unset"),
        (ROOT, "lca", f"user:{GONE}", "none -> unset"),
    ]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (f"users/{ROOT}", {"tier": "none"}),
        (f"users/{BOB}", {"tier": "god"}),
        (f"users/{BOB}", {}),
        (f"roles/{ROLE_A}", {"tier": "Admin"}),
        ("roles/everyone", {"tier": "viewer"}),
        ("users/42", {"tier": "viewer"}),
    ],
)
def test_bad_changes_are_refused(hub, admin_settings, path, body):
    resp = hub.put(f"{TIERS_URL}/{path}", json=body, headers=as_tier(hub, "admin"))
    assert (resp.status_code, resp.json()["error"]) == (400, "invalid_request")
    assert changes(admin_settings) == []


def test_superadmin_row_cannot_be_deleted(hub):
    resp = hub.delete(f"{TIERS_URL}/users/{ROOT}", headers=as_tier(hub, "admin"))
    assert (resp.status_code, resp.json()["error"]) == (400, "invalid_request")


def test_change_takes_effect_at_the_next_refresh(hub):
    admin = as_tier(hub, "admin")
    hub.put(f"{TIERS_URL}/roles/{ROLE_A}", json={"tier": "viewer"}, headers=admin)
    refresh = hub.app.state.tokens.pair(ALICE, "Alice", "viewer", TIER_SCOPES["viewer"])[
        "refresh_token"
    ]
    tiers = []
    for tier in ("producer", "admin"):
        hub.put(f"{TIERS_URL}/users/{ALICE}", json={"tier": tier}, headers=admin)
        pair = hub.post("/hub/auth/refresh", json={"refresh_token": refresh}).json()
        refresh = pair["refresh_token"]
        tiers.append(pair["user"]["tier"])
    assert tiers == ["producer", "admin"]
    hub.put(f"{TIERS_URL}/users/{ALICE}", json={"tier": "none"}, headers=admin)
    refused = hub.post("/hub/auth/refresh", json={"refresh_token": refresh})
    assert (refused.status_code, refused.json()["error"]) == (403, "gate_refused")


def test_roles_come_from_the_bot_and_are_cached(hub, guild, real_clock):
    admin = as_tier(hub, "admin")
    expected = [{"id": ROLE_B, "name": "Producer"}, {"id": ROLE_A, "name": "Caster"}]
    for _ in range(2):
        assert hub.get("/hub/admin/roles", headers=admin).json() == expected
    assert len(guild.calls) == 1
    real_clock.advance(301)
    guild.fail = True
    resp = hub.get("/hub/admin/roles", headers=admin)
    assert (resp.status_code, resp.json()["error"]) == (502, "upstream_failed")


def test_tiers_are_listed_while_discord_is_down(hub, guild):
    store = hub.app.state.tiers
    store.set_role(ROLE_A, "viewer")
    for user_id in (ALICE, BOB, GONE):
        store.set_user(user_id, "viewer")
    guild.fail = True
    admin = as_tier(hub, "admin")
    listing = hub.get(TIERS_URL, headers=admin).json()
    assert [u["name"] for u in listing["users"]] == ["", "", ""]
    assert listing["roles"][0]["name"] == ""
    assert len(guild.calls) == 2  # one for the roles, one for the first user
    guild.fail = False
    listing = hub.get(TIERS_URL, headers=admin).json()
    assert [u["name"] for u in listing["users"]] == ["Alice", "Bob", ""]


def test_live_claims(hub):
    admin = as_tier(hub, "admin")
    assert hub.get("/hub/admin/claims", headers=admin).json() == {"claims": []}
    made = hub.post(
        "/hub/claims",
        json={"channel": "thearchiveslol", "resources": ["voicebots"]},
        headers=as_tier(hub, "producer", ALICE, "Alice"),
    ).json()["claim"]
    (claim,) = hub.get("/hub/admin/claims", headers=admin).json()["claims"]
    assert claim == {**made, "via": "lca"}
    url = f"/hub/claims/{claim['id']}/force-release"
    assert hub.post(url, json={"reason": "test"}, headers=admin).status_code == 200
    assert hub.get("/hub/admin/claims", headers=admin).json() == {"claims": []}


# --- import-voicebots-permissions -------------------------------------------------


@pytest.fixture
def permissions_file(tmp_path):
    path = tmp_path / "permissions.json"
    path.write_text(
        json.dumps(
            {
                "guilds": {
                    GUILD: {
                        "roles": {
                            ROLE_A: {"tier": "viewer", "label": "Caster"},
                            ROLE_B: {"tier": "user"},
                            ROLE_C: {"actions": {"mute": True}},
                        },
                        "users": {
                            ALICE: {"tier": "admin"},
                            BOB: {"tier": "user", "actions": {"stop": False}},
                            ROOT: {"tier": "viewer"},
                            "someone": {"tier": "admin"},
                        },
                        "defaultTier": "viewer",
                        "denyOthers": True,
                    },
                    OTHER_GUILD: {"roles": {}, "users": {GONE: {"tier": "admin"}}},
                },
                "_default": {"roles": {}, "users": {GONE: {"tier": "admin"}}},
            }
        )
    )
    return path


def run_import(settings, path, *extra, guild=GUILD) -> int:
    return manage.main(
        ["import-voicebots-permissions", str(path), "--guild", guild, *extra], settings=settings
    )


def rows(settings, guild=GUILD) -> dict[str, str]:
    db = Database(settings.db_path)
    db.open()
    try:
        listing = TierStore(db, settings, time.time, guild_id=guild).list()
    finally:
        db.close()
    return {row["id"]: row["tier"] for row in listing["roles"] + listing["users"]}


IMPORTED = {ROLE_A: "viewer", ROLE_B: "producer", ALICE: "admin", BOB: "producer"}


def test_import_writes_only_the_named_guild(admin_settings, permissions_file, capsys):
    assert run_import(admin_settings, permissions_file) == 0
    out = capsys.readouterr().out
    assert rows(admin_settings) == IMPORTED
    assert f"role {ROLE_B}: unset -> producer" in out
    assert f"warning: role {ROLE_C}: skipped, no usable tier" in out
    assert f"warning: user {BOB}: per-action settings are not imported (stop=off)" in out
    assert f"user {ROOT}: skipped" in out
    assert "warning: user someone: skipped" in out
    assert out.endswith("4 written\n")
    assert [(via, detail) for _, via, _, detail in changes(admin_settings)] == [
        ("cli", "unset -> viewer"),
        ("cli", "unset -> producer"),
        ("cli", "unset -> admin"),
        ("cli", "unset -> producer"),
    ]


def test_import_dry_run_writes_nothing(admin_settings, permissions_file, capsys):
    assert run_import(admin_settings, permissions_file, "--dry-run", "--overwrite") == 0
    assert "4 would be written (dry run)" in capsys.readouterr().out
    assert rows(admin_settings) == {}
    assert changes(admin_settings) == []


def test_import_keeps_existing_rows_unless_overwrite(admin_settings, permissions_file, capsys):
    manage.main(["tier-set", "--user", ALICE, "none"], settings=admin_settings)
    assert run_import(admin_settings, permissions_file) == 0
    assert f"user {ALICE}: kept none" in capsys.readouterr().out
    assert rows(admin_settings) == {**IMPORTED, ALICE: "none"}
    assert run_import(admin_settings, permissions_file, "--overwrite") == 0
    assert capsys.readouterr().out.endswith("1 written\n")
    assert rows(admin_settings) == IMPORTED


def test_import_errors(admin_settings, permissions_file, tmp_path, capsys):
    missing = "900000000000000003"
    assert run_import(admin_settings, permissions_file, guild=missing) == 1
    assert "no grants of its own" in capsys.readouterr().err
    assert run_import(admin_settings, tmp_path / "nope.json") == 1
    broken = tmp_path / "broken.json"
    broken.write_text("[")
    assert run_import(admin_settings, broken) == 1
    assert run_import(admin_settings, permissions_file, "--dry-run", guild=OTHER_GUILD) == 0
    assert f"warning: tiers count only on {GUILD}" in capsys.readouterr().out


# --- tiers belong to one guild ----------------------------------------------------


def hub_for(settings, guild_id: str, roles: dict[str, list[str]]):
    """A hub governing ``guild_id``, on the same database, with these members."""

    def discord(request: httpx.Request) -> httpx.Response:
        assert f"/guilds/{guild_id}/" in request.url.path
        user_id = request.url.path.rsplit("/", 1)[1]
        if user_id not in roles:
            return httpx.Response(404)
        return httpx.Response(200, json={"user": {"username": "X"}, "roles": roles[user_id]})

    settings = dataclasses.replace(settings, discord_guild_id=guild_id)
    return TestClient(create_app(settings, discord_transport=httpx.MockTransport(discord)))


def test_tiers_do_not_follow_a_user_to_another_guild(admin_settings):
    """ALICE and BOB are in both servers; access given in one must not reach the other."""
    members = {ALICE: [ROLE_A], BOB: [ROLE_B], ROOT: []}
    with hub_for(admin_settings, GUILD, members) as test_hub:
        admin = as_tier(test_hub, "admin")
        test_hub.put(f"{TIERS_URL}/users/{ALICE}", json={"tier": "admin"}, headers=admin)
        test_hub.put(f"{TIERS_URL}/roles/{ROLE_B}", json={"tier": "producer"}, headers=admin)
        state = test_hub.app.state
        assert state.gate.check(ALICE).tier == "admin"
        assert state.gate.check(BOB).tier == "producer"
        refresh = state.tokens.pair(ALICE, "Alice", "admin", TIER_SCOPES["admin"])["refresh_token"]
        secret = state.services.create("svc_voicebots")

    with hub_for(admin_settings, OTHER_GUILD, members) as real_hub:
        admin = as_tier(real_hub, "admin")
        listing = real_hub.get(TIERS_URL, headers=admin).json()
        assert (listing["roles"], listing["users"]) == ([], [])
        # A sign-in kept from the test server is refused, and so are the web panels.
        resp = real_hub.post("/hub/auth/refresh", json={"refresh_token": refresh})
        assert (resp.status_code, resp.json()["error"]) == (403, "gate_refused")
        for user_id in (ALICE, BOB):
            headers = {
                "Authorization": f"Service svc_voicebots:{secret}",
                "X-On-Behalf-Of": user_id,
            }
            found = real_hub.get(f"/hub/svc/user/{user_id}", headers=headers).json()
            assert (found["tier"], found["scopes"]) == ("none", [])
        # Their tier here is their own, and changing it leaves the test server alone.
        real_hub.put(f"{TIERS_URL}/users/{ALICE}", json={"tier": "viewer"}, headers=admin)
        assert real_hub.app.state.gate.check(ALICE).tier == "viewer"
        real_hub.delete(f"{TIERS_URL}/roles/{ROLE_B}", headers=admin)
    assert rows(admin_settings, GUILD) == {ALICE: "admin", ROLE_B: "producer"}
    assert rows(admin_settings, OTHER_GUILD) == {ALICE: "viewer"}


def test_import_for_another_guild_does_not_apply_yet(admin_settings, permissions_file):
    assert run_import(admin_settings, permissions_file, guild=OTHER_GUILD) == 0
    assert rows(admin_settings, GUILD) == {}
    assert rows(admin_settings, OTHER_GUILD) == {GONE: "admin"}
    assert changes(admin_settings, OTHER_GUILD) == [("", "cli", f"user:{GONE}", "unset -> admin")]


def test_rows_without_a_guild_are_dropped_on_upgrade(admin_settings):
    db = Database(admin_settings.db_path)
    db.open()
    for table, column in (("role_tiers", "role_id"), ("user_tiers", "user_id")):
        db.conn.execute(f"DROP TABLE {table}")
        db.conn.execute(
            f"CREATE TABLE {table} ({column} TEXT PRIMARY KEY, tier TEXT, updated_at INTEGER)"
        )
        db.conn.execute(f"INSERT INTO {table} VALUES(?, 'admin', 0)", (ALICE,))
    db.close()
    assert rows(admin_settings) == {}
    assert manage.main(["tier-set", "--user", ALICE, "viewer"], settings=admin_settings) == 0
    assert rows(admin_settings) == {ALICE: "viewer"}


def test_cli_needs_to_know_the_guild(admin_settings, capsys):
    unset = dataclasses.replace(admin_settings, discord_guild_id="")
    assert manage.main(["tier-set", "--user", ALICE, "admin"], settings=unset) == 1
    assert "HUB_DISCORD_GUILD_ID is not set" in capsys.readouterr().err
