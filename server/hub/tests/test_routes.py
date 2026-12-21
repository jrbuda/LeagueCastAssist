from __future__ import annotations

import jwt
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.keys import KeyStore
from app.main import create_app


class EchoBody(BaseModel):
    channel: str


def test_health_ok_with_a_key(client):
    resp = client.get("/hub/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["version"]
    assert body["active_kid"] == client.app.state.keys.active_kid()


def test_health_503_without_a_key(client, settings, clock):
    # A key store over an empty directory has no active key.
    client.app.state.keys = KeyStore(settings.key_dir + "-empty", clock=clock)
    resp = client.get("/hub/health")
    assert resp.status_code == 503
    assert resp.json() == {
        "ok": False,
        "error": "no_signing_key",
        "detail": resp.json()["detail"],
    }


def test_jwks_shape_and_cache_header(client):
    resp = client.get("/hub/.well-known/jwks.json")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "max-age=300"
    keys = resp.json()["keys"]
    assert len(keys) == 1
    key = keys[0]
    assert set(key) == {"kty", "crv", "x", "kid", "alg", "use"}
    assert (key["kty"], key["crv"], key["alg"], key["use"]) == ("OKP", "Ed25519", "EdDSA", "sig")
    assert "d" not in key  # never the private part


def test_jwks_empty_is_503(client, settings, clock):
    client.app.state.keys = KeyStore(settings.key_dir + "-empty", clock=clock)
    resp = client.get("/hub/.well-known/jwks.json")
    assert resp.status_code == 503
    assert resp.json()["error"] == "no_signing_key"
    assert resp.json()["ok"] is False


def test_signed_token_verifies_against_jwks(client, settings):
    token = client.app.state.keys.sign({"sub": "1234", "iss": settings.issuer})
    header = jwt.get_unverified_header(token)
    assert header["alg"] == "EdDSA"
    assert header["typ"] == "JWT"
    jwks = client.get("/hub/.well-known/jwks.json").json()
    (jwk,) = [k for k in jwks["keys"] if k["kid"] == header["kid"]]
    public = jwt.PyJWK(jwk).key
    claims = jwt.decode(token, public, algorithms=["EdDSA"], issuer=settings.issuer)
    assert claims["sub"] == "1234"


def test_channels_are_public(client):
    resp = client.get("/hub/channels")
    assert resp.status_code == 200
    assert resp.json() == {"channels": ["thearchiveslol", "thearchiveslol2", "thearchiveslol3"]}


def test_keys_survive_a_restart(settings, clock):
    with TestClient(create_app(settings, clock=clock)) as first:
        kid = first.get("/hub/health").json()["active_kid"]
    with TestClient(create_app(settings, clock=clock)) as second:
        assert second.get("/hub/health").json()["active_kid"] == kid
        assert [k["kid"] for k in second.get("/hub/.well-known/jwks.json").json()["keys"]] == [kid]


def test_unknown_route_uses_contract_shape(client):
    for path in ("/hub/nope", "/elsewhere"):
        resp = client.get(path)
        assert resp.status_code == 404
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "not_found"
        assert isinstance(body["detail"], str) and body["detail"]


def test_validation_error_uses_contract_shape(client):
    @client.app.post("/hub/_echo")
    def echo(body: EchoBody) -> dict:
        return {"channel": body.channel}

    resp = client.post("/hub/_echo", json={"wrong": 1})
    assert resp.status_code == 400
    body = resp.json()
    assert body["ok"] is False
    assert body["error"] == "invalid_request"
    assert "channel" in body["detail"]


def test_wrong_method_uses_contract_shape(client):
    resp = client.post("/hub/health")
    assert resp.status_code == 405
    assert resp.json()["ok"] is False
    assert resp.json()["error"] == "invalid_request"
