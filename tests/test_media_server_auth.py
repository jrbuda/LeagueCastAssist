"""The media server's token check (contract §3.5, §11.4), with a locally made Ed25519 JWKS."""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jwt.algorithms import OKPAlgorithm

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
ISSUER = "https://lca.budaslounge.com/hub"
KID = "test-key-1"
LEGACY = "legacy-secret-value"


@pytest.fixture
def key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture
def server(tmp_path, monkeypatch, key):  # noqa: ANN001, ANN201
    tokens = tmp_path / "tokens.json"
    digest = hashlib.sha256(LEGACY.encode()).hexdigest()
    tokens.write_text(json.dumps({"tokens": [{"id": "old", "sha256": digest, "enabled": True}]}))
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"library_version": "1", "tracks": []}))
    monkeypatch.setenv("LCA_TOKENS_FILE", str(tokens))
    monkeypatch.setenv("LCA_MANIFEST", str(manifest))
    monkeypatch.setenv("LCA_MEDIA_ROOT", str(tmp_path))
    monkeypatch.setenv("LCA_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.syspath_prepend(str(SERVER_DIR))
    sys.modules.pop("lca_server", None)
    module = importlib.import_module("lca_server")
    jwk = json.loads(OKPAlgorithm.to_jwk(key.public_key()))
    module.HUB_KEYS = module.HubKeys("unused", fetch=lambda _url: {"keys": [{**jwk, "kid": KID}]})
    yield module
    sys.modules.pop("lca_server", None)


def token(key: Ed25519PrivateKey, kid: str = KID, **changes) -> str:  # noqa: ANN003
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "sub": "185223223892377611",
        "name": "BigBuda",
        "aud": ["hub", "voicebots", "overlay", "leaguestream", "media"],
        "server": "1439433626721976454",
        "tier": "producer",
        "scopes": ["voicebots:view", "media:read"],
        "iat": now,
        "nbf": now,
        "exp": now + 600,
        "jti": "abc",
        "typ": "access",
    }
    claims.update(changes)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="EdDSA", headers={"kid": kid})


def get(server, headers: dict[str, str]):  # noqa: ANN001, ANN201
    return server.app.test_client().get("/music/manifest.json", headers=headers)


def bearer(value: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {value}"}


def error(response) -> tuple[int, str]:  # noqa: ANN001
    return response.status_code, response.get_json()["error"]


def test_hub_token_accepted(server, key) -> None:  # noqa: ANN001
    response = get(server, bearer(token(key)))
    assert response.status_code == 200
    assert response.headers["X-LCA-Token-Id"] == "hub:185223223892377611"


def test_media_files_need_it_too(server, key, tmp_path) -> None:  # noqa: ANN001
    (tmp_path / "a.mp3").write_bytes(b"ID3")
    client = server.app.test_client()
    assert client.get("/media/a.mp3").status_code == 401
    assert client.get("/media/a.mp3", headers=bearer(token(key))).status_code == 200


def test_missing_token(server) -> None:  # noqa: ANN001
    assert error(get(server, {})) == (401, "token_missing")


@pytest.mark.parametrize(
    "changes",
    [
        {"aud": ["hub", "voicebots"]},  # wrong aud
        {"aud": "voicebots"},
        {"iss": "https://evil.example/hub"},
        {"exp": int(time.time()) - 31, "nbf": int(time.time()) - 700},  # expired past skew
        {"nbf": int(time.time()) + 3600},  # not yet valid, however slow the run is
        {"typ": "refresh"},
        {"exp": None},
    ],
)
def test_bad_hub_tokens_are_invalid(server, key, changes) -> None:  # noqa: ANN001
    assert error(get(server, bearer(token(key, **changes)))) == (401, "token_invalid")


def test_within_30_seconds_of_skew_still_works(server, key) -> None:  # noqa: ANN001
    now = int(time.time())
    assert get(server, bearer(token(key, exp=now - 20, nbf=now - 600))).status_code == 200


def test_missing_media_read_is_not_permitted(server, key) -> None:  # noqa: ANN001
    response = get(server, bearer(token(key, scopes=["voicebots:view"])))
    assert error(response) == (403, "not_permitted")


def test_other_signers_and_unknown_kids_are_invalid(server, key) -> None:  # noqa: ANN001
    other = Ed25519PrivateKey.generate()
    assert error(get(server, bearer(token(other)))) == (401, "token_invalid")
    assert error(get(server, bearer(token(key, kid="nope")))) == (401, "token_invalid")
    assert error(get(server, bearer("not.a.jwt"))) == (401, "token_invalid")


def test_a_claim_token_for_media_is_read_only_enough(server, key) -> None:  # noqa: ANN001
    claim = token(key, aud="media", typ="claim")
    assert get(server, bearer(claim)).status_code == 200


def test_legacy_token_accepted_while_enabled(server) -> None:  # noqa: ANN001
    server.LEGACY_TOKENS = True
    assert get(server, {"X-LCA-Token": LEGACY}).status_code == 200
    assert get(server, bearer(LEGACY)).status_code == 200
    assert error(get(server, {"X-LCA-Token": "wrong"})) == (401, "token_invalid")


def test_legacy_token_refused_when_disabled(server, key) -> None:  # noqa: ANN001
    server.LEGACY_TOKENS = False
    assert error(get(server, {"X-LCA-Token": LEGACY})) == (401, "token_invalid")
    assert get(server, bearer(token(key))).status_code == 200


def test_legacy_switch_reads_the_environment(tmp_path, monkeypatch, key) -> None:  # noqa: ANN001
    monkeypatch.setenv("LCA_LEGACY_TOKENS", "0")
    monkeypatch.setenv("LCA_LOG_DIR", str(tmp_path))
    monkeypatch.syspath_prepend(str(SERVER_DIR))
    sys.modules.pop("lca_server", None)
    try:
        assert importlib.import_module("lca_server").LEGACY_TOKENS is False
    finally:
        sys.modules.pop("lca_server", None)


def test_tokens_are_not_logged(server, key, caplog) -> None:  # noqa: ANN001
    hub_token = token(key, scopes=[])
    with caplog.at_level("DEBUG"):
        get(server, bearer(hub_token))
        get(server, {"X-LCA-Token": LEGACY})
    assert hub_token not in caplog.text and LEGACY not in caplog.text


class Fetches:
    def __init__(self, jwks: dict) -> None:
        self.jwks = jwks
        self.count = 0
        self.fail = False

    def __call__(self, _url: str) -> dict:
        self.count += 1
        if self.fail:
            raise OSError("down")
        return self.jwks


def test_jwks_cache_refetch_rules(server, key) -> None:  # noqa: ANN001
    jwk = {**json.loads(OKPAlgorithm.to_jwk(key.public_key())), "kid": KID}
    fetches = Fetches({"keys": [jwk]})
    now = [1000.0]
    keys = server.HubKeys("u", fetch=fetches, clock=lambda: now[0])
    assert keys.key_for(KID) is not None and fetches.count == 1
    now[0] += 299
    keys.key_for(KID)
    assert fetches.count == 1  # cached for 5 minutes
    keys.key_for("new")
    assert fetches.count == 2  # unknown kid: refetch at once
    now[0] += 5
    keys.key_for("new")
    assert fetches.count == 2  # but never more than once per 10 s
    now[0] += 400
    fetches.fail = True
    assert keys.key_for(KID) is not None  # the last good set survives a failed fetch
    assert fetches.count == 3


def test_a_broken_music_list_never_looks_empty(server, tmp_path) -> None:  # noqa: ANN001
    before = server.MANIFEST.raw()
    server.MANIFEST._path.write_text("{ half a fi")
    server.MANIFEST.reload()
    assert server.MANIFEST.raw() == before
    server.MANIFEST._path.unlink()
    assert server.ManifestStore(server.MANIFEST._path).payload() == {}


def test_the_address_is_the_one_that_apache_saw(server) -> None:  # noqa: ANN001
    with server.app.test_request_context(headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.9"}):
        assert server.client_ip() == "203.0.113.9"
