from __future__ import annotations

import json
import os
import stat

import pytest

import manage
from app.config import Settings
from app.keys import DAY, KeyStore, KeyStoreError


def test_first_start_creates_an_active_key(tmp_path, clock):
    store = KeyStore(str(tmp_path / "keys"), clock=clock)
    kid = store.ensure_initial_key()
    assert kid is not None
    assert store.active_kid() == kid
    date_part, rand_part = kid.split("-")
    assert date_part == "20261211"
    assert len(rand_part) == 6 and int(rand_part, 16) >= 0
    state = json.loads((tmp_path / "keys" / "keys.json").read_text())
    assert state == {
        "active": kid,
        "keys": {kid: {"published_at": int(clock()), "retired_at": None}},
    }
    # A second start keeps the same key.
    assert KeyStore(str(tmp_path / "keys"), clock=clock).ensure_initial_key() == kid


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_key_files_are_private(tmp_path, clock):
    store = KeyStore(str(tmp_path / "keys"), clock=clock)
    kid = store.ensure_initial_key()
    second = store.create_key()
    for name in (f"{kid}.pem", f"{second}.pem", "keys.json"):
        mode = stat.S_IMODE(os.stat(tmp_path / "keys" / name).st_mode)
        assert mode == 0o600, name
    assert stat.S_IMODE(os.stat(tmp_path / "keys").st_mode) == 0o700


def test_activate_refused_before_24_hours(tmp_path, clock):
    store = KeyStore(str(tmp_path / "keys"), clock=clock)
    first = store.ensure_initial_key()
    new = store.create_key()
    assert store.active_kid() == first
    clock.advance(DAY - 1)
    with pytest.raises(KeyStoreError, match="24 h"):
        store.activate(new)
    assert store.active_kid() == first
    clock.advance(1)
    store.activate(new)
    assert store.active_kid() == new


def test_retire_refused_for_active_key(tmp_path, clock):
    store = KeyStore(str(tmp_path / "keys"), clock=clock)
    kid = store.ensure_initial_key()
    with pytest.raises(KeyStoreError, match="active"):
        store.retire(kid)


def test_retired_key_leaves_jwks_after_24_hours(tmp_path, clock):
    store = KeyStore(str(tmp_path / "keys"), clock=clock)
    old = store.ensure_initial_key()
    new = store.create_key()
    clock.advance(DAY)
    store.activate(new)
    store.retire(old)
    assert {k["kid"] for k in store.jwks()["keys"]} == {old, new}
    clock.advance(DAY - 1)
    assert {k["kid"] for k in store.jwks()["keys"]} == {old, new}
    clock.advance(1)
    assert {k["kid"] for k in store.jwks()["keys"]} == {new}


def test_running_store_sees_cli_changes(tmp_path, clock):
    settings = Settings(key_dir=str(tmp_path / "keys"))
    running = KeyStore(settings.key_dir, clock=clock)
    first = running.ensure_initial_key()

    assert manage.main(["key-create"], settings=settings) == 0
    (new,) = set(json.loads((tmp_path / "keys" / "keys.json").read_text())["keys"]) - {first}
    assert {k["kid"] for k in running.jwks()["keys"]} == {first, new}

    # The CLI uses the real clock, so the new key is too young to activate.
    assert manage.main(["key-activate", new], settings=settings) == 1
    assert manage.main(["key-retire", first], settings=settings) == 1
    assert running.active_kid() == first


def test_sign_without_active_key_refused(tmp_path, clock):
    store = KeyStore(str(tmp_path / "keys"), clock=clock)
    with pytest.raises(KeyStoreError):
        store.sign({"sub": "x"})
