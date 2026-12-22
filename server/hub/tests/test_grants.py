"""Grants on top of the producer tier (contract §4.3)."""

# ruff: noqa: F811

from __future__ import annotations

import pytest

import manage
from app.permissions import ALL_SCOPES, GRANTABLE_SCOPES
from test_claims import create
from test_service_api import audit_lines
from test_testers import (  # noqa: F401
    ADA,
    CH1,
    HOME,
    LOUNGE,
    OWNER,
    PAT,
    ROLE_ADMIN,
    ROLE_PRODUCER,
    Session,
    discord,
    hub,
    make_tester,
    real_clock,
    server_settings,
)

SOLO, REPLAY = GRANTABLE_SCOPES
ROLE_URL = f"/hub/admin/grants/roles/{ROLE_PRODUCER}"
USER_URL = f"/hub/admin/grants/users/{PAT}"


@pytest.fixture
def ada(hub):
    return Session(hub, ADA).on()


def grant(client, admin, url, *scopes):
    return client.put(url, json={"scopes": list(scopes)}, headers=admin.headers)


def granted(session) -> set[str]:
    return set(session.on().user["scopes"]) & set(GRANTABLE_SCOPES)


@pytest.mark.parametrize("url", [ROLE_URL, USER_URL])
def test_a_grant_lets_a_producer_autostream(hub, ada, url):
    pat = Session(hub, PAT)
    assert granted(pat) == set()
    assert create(hub, pat.headers, CH1, [f"autostream:{CH1}"]).status_code == 403
    assert grant(hub, ada, url, SOLO).json() == {"ok": True}
    assert granted(pat) == {SOLO}
    assert create(hub, pat.headers, CH1, [f"autostream:{CH1}"]).status_code == 201


def test_role_and_user_grants_add_up_and_can_be_removed(hub, ada):
    pat = Session(hub, PAT)
    grant(hub, ada, ROLE_URL, SOLO)
    grant(hub, ada, USER_URL, REPLAY)
    assert granted(pat) == {SOLO, REPLAY}
    grant(hub, ada, ROLE_URL)  # an empty list removes it
    assert granted(pat) == {REPLAY}
    grant(hub, ada, USER_URL, SOLO)  # the whole list is replaced
    assert granted(pat) == {SOLO}
    grant(hub, ada, USER_URL)
    assert granted(pat) == set()
    assert create(hub, pat.headers, CH1, [f"autostream:{CH1}"]).status_code == 403


def test_a_viewer_gains_nothing_and_an_admin_nothing_twice(hub, ada):
    grant(hub, ada, USER_URL, SOLO, REPLAY)
    hub.app.state.tiers.set_user(PAT, "viewer")
    pat = Session(hub, PAT)
    assert granted(pat) == set()
    assert create(hub, pat.headers, CH1, [f"autostream:{CH1}"]).status_code == 403
    grant(hub, ada, f"/hub/admin/grants/roles/{ROLE_ADMIN}", SOLO)
    assert sorted(ada.on().user["scopes"]) == sorted(ALL_SCOPES)


def test_grants_give_nothing_on_a_test_server(hub, ada):
    grant(hub, ada, USER_URL, SOLO, REPLAY)
    grant(hub, ada, ROLE_URL, SOLO, REPLAY)
    make_tester(hub, PAT)
    pat = Session(hub, PAT)
    assert granted(pat) == {SOLO, REPLAY}
    assert not set(pat.on(LOUNGE).user["scopes"]) & set(GRANTABLE_SCOPES)


def test_a_shared_tester_has_both(hub):
    hub.app.state.testers.set(LOUNGE, PAT, True)
    pat = Session(hub, PAT).on(LOUNGE)
    assert {SOLO, REPLAY, "leaguestream:pov", "overlay:publish"} <= set(pat.user["scopes"])
    assert create(hub, pat.headers, CH1, [f"autostream:{CH1}"]).status_code == 201


def test_listing_and_audit(hub, ada, server_settings):
    grant(hub, ada, ROLE_URL, REPLAY, SOLO, SOLO)
    grant(hub, ada, ROLE_URL, SOLO, REPLAY)  # no change
    grant(hub, ada, USER_URL, SOLO)
    listing = hub.get("/hub/admin/tiers", headers=ada.headers).json()["grants"]
    assert [(r["id"], r["scopes"]) for r in listing["roles"]] == [(ROLE_PRODUCER, [SOLO, REPLAY])]
    assert listing["users"] == [{"id": PAT, "name": "U1", "scopes": [SOLO]}]
    grant(hub, ada, ROLE_URL)
    lines = [a for a in audit_lines(server_settings) if a["action"] == "permissions.change"]
    assert [(a["actor_id"], a["server"], a["target"], a["detail"]) for a in lines] == [
        (ADA, HOME, f"role:{ROLE_PRODUCER}", f"grants: none -> {SOLO},{REPLAY}"),
        (ADA, HOME, f"user:{PAT}", f"grants: none -> {SOLO}"),
        (ADA, HOME, f"role:{ROLE_PRODUCER}", f"grants: {SOLO},{REPLAY} -> none"),
    ]


@pytest.mark.parametrize(
    ("url", "body"),
    [
        (USER_URL, {"scopes": ["hub:admin"]}),
        (USER_URL, {"scopes": [SOLO, "leaguestream:pov"]}),
        (USER_URL, {"scopes": SOLO}),
        (USER_URL, {}),
        ("/hub/admin/grants/users/42", {"scopes": [SOLO]}),
        ("/hub/admin/grants/roles/everyone", {"scopes": [SOLO]}),
    ],
)
def test_bad_grants_are_refused(hub, ada, url, body):
    resp = hub.put(url, json=body, headers=ada.headers)
    assert (resp.status_code, resp.json()["error"]) == (400, "invalid_request")
    assert granted(Session(hub, PAT)) == set()


def test_the_same_on_the_server(hub, server_settings, capsys):
    pat = Session(hub, PAT)

    def run(*args: str) -> str:
        assert manage.main(list(args), settings=server_settings) == 0
        return capsys.readouterr().out

    run("grant-set", "--role", ROLE_PRODUCER, SOLO, REPLAY)
    assert granted(pat) == {SOLO, REPLAY}
    assert f"grant role {ROLE_PRODUCER}: {SOLO}, {REPLAY}" in run("tier-list")
    run("grant-clear", "--role", ROLE_PRODUCER)
    assert granted(pat) == set()
    with pytest.raises(SystemExit):
        manage.main(["grant-set", "--user", OWNER, "hub:admin"], settings=server_settings)
    lines = audit_lines(server_settings)
    last = [a for a in lines if a["action"] == "permissions.change"][-1]
    assert (last["via"], last["server"], last["detail"]) == (
        "cli",
        HOME,
        f"grants: {SOLO},{REPLAY} -> none",
    )
