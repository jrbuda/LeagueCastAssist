"""Ed25519 signing keys, the JWKS and key rotation (contract §3.1).

One PEM file per key in ``HUB_KEY_DIR`` (mode 600, directory mode 700). The
rotation state lives in ``HUB_KEY_DIR/keys.json``::

    {"active": kid, "keys": {kid: {"published_at": ts, "retired_at": ts | null}}}

``manage.py`` changes the state while the hub runs; the hub rereads
``keys.json`` whenever the file changes, so no restart is needed.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

log = logging.getLogger("lca.hub")

DAY = 24 * 60 * 60
# A new key is published this long before it may sign, and a retired key stays
# in the JWKS this long after it stops signing.
PUBLISH_LEAD = DAY
RETIRED_GRACE = DAY

STATE_FILE = "keys.json"


class KeyStoreError(Exception):
    """A key operation was refused; the message says why."""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _write_private(path: str, data: bytes, *, exclusive: bool) -> None:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


class KeyStore:
    def __init__(self, key_dir: str, *, clock: Callable[[], float] = time.time) -> None:
        self.key_dir = key_dir
        self.clock = clock
        self._lock = threading.RLock()
        self._state: dict[str, Any] = {"active": None, "keys": {}}
        self._stamp: tuple[int, int] | None = None
        self._private: dict[str, Ed25519PrivateKey] = {}

    # -- files -------------------------------------------------------------

    @property
    def _state_path(self) -> str:
        return os.path.join(self.key_dir, STATE_FILE)

    def _pem_path(self, kid: str) -> str:
        return os.path.join(self.key_dir, f"{kid}.pem")

    def _ensure_dir(self) -> None:
        os.makedirs(self.key_dir, mode=0o700, exist_ok=True)
        os.chmod(self.key_dir, 0o700)

    def _state_now(self) -> dict[str, Any]:
        """Return the state, rereading ``keys.json`` if it changed on disk."""
        try:
            st = os.stat(self._state_path)
        except FileNotFoundError:
            self._state, self._stamp = {"active": None, "keys": {}}, None
            return self._state
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp != self._stamp:
            with open(self._state_path, encoding="utf-8") as fh:
                state = json.load(fh)
            state.setdefault("active", None)
            state.setdefault("keys", {})
            self._state, self._stamp = state, stamp
        return self._state

    def _save(self, state: dict[str, Any]) -> None:
        self._ensure_dir()
        tmp = self._state_path + ".tmp"
        _write_private(tmp, json.dumps(state, indent=2, sort_keys=True).encode(), exclusive=False)
        os.replace(tmp, self._state_path)
        st = os.stat(self._state_path)
        self._state, self._stamp = state, (st.st_mtime_ns, st.st_size)

    def _load_private(self, kid: str) -> Ed25519PrivateKey | None:
        key = self._private.get(kid)
        if key is not None:
            return key
        try:
            with open(self._pem_path(kid), "rb") as fh:
                loaded = serialization.load_pem_private_key(fh.read(), password=None)
        except FileNotFoundError:
            log.error("key file for kid %s is missing", kid)
            return None
        if not isinstance(loaded, Ed25519PrivateKey):
            log.error("key file for kid %s is not an Ed25519 key", kid)
            return None
        self._private[kid] = loaded
        return loaded

    # -- operations ----------------------------------------------------------

    def _new_kid(self, state: dict[str, Any]) -> str:
        day = datetime.fromtimestamp(self.clock(), tz=timezone.utc).strftime("%Y%m%d")
        while True:
            kid = f"{day}-{secrets.token_hex(3)}"
            if kid not in state["keys"] and not os.path.exists(self._pem_path(kid)):
                return kid

    def create_key(self, *, activate: bool = False) -> str:
        """Publish a new key. It may sign only after ``PUBLISH_LEAD`` unless ``activate``."""
        with self._lock:
            self._ensure_dir()
            state = json.loads(json.dumps(self._state_now()))
            kid = self._new_kid(state)
            private = Ed25519PrivateKey.generate()
            pem = private.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            _write_private(self._pem_path(kid), pem, exclusive=True)
            state["keys"][kid] = {"published_at": int(self.clock()), "retired_at": None}
            if activate:
                state["active"] = kid
            self._save(state)
            self._private[kid] = private
            log.info("key %s published%s", kid, " and active" if activate else "")
            return kid

    def ensure_initial_key(self) -> str | None:
        """On first start (no keys at all) create a key and make it active at once."""
        with self._lock:
            state = self._state_now()
            if not state["keys"]:
                return self.create_key(activate=True)
            return self.active_kid()

    def activate(self, kid: str) -> None:
        with self._lock:
            state = json.loads(json.dumps(self._state_now()))
            meta = state["keys"].get(kid)
            if meta is None:
                raise KeyStoreError(f"unknown key {kid}")
            if meta["retired_at"] is not None:
                raise KeyStoreError(f"key {kid} is retired")
            age = self.clock() - meta["published_at"]
            if age < PUBLISH_LEAD:
                hours = (PUBLISH_LEAD - age) / 3600
                raise KeyStoreError(
                    f"key {kid} was published less than 24 h ago; wait {hours:.1f} h more"
                )
            if self._load_private(kid) is None:
                raise KeyStoreError(f"key file for {kid} is missing")
            state["active"] = kid
            self._save(state)
            log.info("key %s is now active", kid)

    def retire(self, kid: str) -> None:
        with self._lock:
            state = json.loads(json.dumps(self._state_now()))
            meta = state["keys"].get(kid)
            if meta is None:
                raise KeyStoreError(f"unknown key {kid}")
            if state["active"] == kid:
                raise KeyStoreError(f"key {kid} is the active key; activate another first")
            if meta["retired_at"] is not None:
                raise KeyStoreError(f"key {kid} is already retired")
            meta["retired_at"] = int(self.clock())
            self._save(state)
            log.info("key %s retired", kid)

    # -- reads -----------------------------------------------------------------

    def active_kid(self) -> str | None:
        """The kid that signs now, or ``None`` when no usable key is active."""
        with self._lock:
            state = self._state_now()
            kid = state["active"]
            if not kid or kid not in state["keys"]:
                return None
            if state["keys"][kid]["retired_at"] is not None:
                return None
            if self._load_private(kid) is None:
                return None
            return kid

    def jwks(self) -> dict[str, Any]:
        """Keys not retired, plus retired keys for ``RETIRED_GRACE`` after retirement."""
        with self._lock:
            state = self._state_now()
            now = self.clock()
            keys = []
            for kid in sorted(state["keys"]):
                retired_at = state["keys"][kid]["retired_at"]
                if retired_at is not None and now - retired_at >= RETIRED_GRACE:
                    continue
                private = self._load_private(kid)
                if private is None:
                    continue
                raw = private.public_key().public_bytes(
                    serialization.Encoding.Raw, serialization.PublicFormat.Raw
                )
                keys.append(
                    {
                        "kty": "OKP",
                        "crv": "Ed25519",
                        "x": _b64url(raw),
                        "kid": kid,
                        "alg": "EdDSA",
                        "use": "sig",
                    }
                )
            return {"keys": keys}

    def sign(self, claims: dict[str, Any]) -> str:
        """Sign ``claims`` with the active key and set the ``kid`` header."""
        with self._lock:
            kid = self.active_kid()
            if kid is None:
                raise KeyStoreError("no active signing key")
            private = self._load_private(kid)
            assert private is not None
            return jwt.encode(
                claims, private, algorithm="EdDSA", headers={"kid": kid, "typ": "JWT"}
            )
