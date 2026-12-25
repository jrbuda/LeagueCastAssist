"""Sign-in and tokens (contract §2.1, §3.4). Safe to use from several threads."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlencode

import httpx

from league_cast_assist.hub.errors import (
    BAD_RESPONSE,
    NOT_SIGNED_IN,
    SIGN_IN_FAILED,
    UNREACHABLE,
    HubError,
)
from league_cast_assist.hub.loopback import LoopbackListener
from league_cast_assist.hub.token_store import TokenStore

LOGGER = logging.getLogger(__name__)

REFRESH_BELOW_SECONDS = 120
# The hub sends a keep-alive every 2 s; this much silence means the stream is dead.
STREAM_READ_TIMEOUT = 30


@dataclass(frozen=True)
class HubServer:
    id: str
    name: str


@dataclass(frozen=True)
class HubUser:
    id: str
    name: str
    server: str
    tier: str
    scopes: tuple[str, ...]
    servers: tuple[HubServer, ...]
    superadmin: bool


class HubClient:
    """``user_id``, ``user_name`` and ``server`` are what settings.json remembers.

    ``user`` is known only once this run has a token pair.
    """

    def __init__(
        self,
        base_url: str,
        store: TokenStore,
        http: httpx.Client,
        *,
        user_id: str | None = None,
        user_name: str | None = None,
        server: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_signed_out: Callable[[str], object] = lambda reason: None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._store = store
        self._http = http
        self._clock = clock
        # Called, from any thread, when the hub ends the sign-in by itself.
        self.on_signed_out = on_signed_out
        self._lock = threading.RLock()
        self._access_token: str | None = None
        self._access_until = 0.0
        self.user_id = user_id
        self.user_name = user_name
        self.server = server  # the user's choice; None is the hub's default
        self.user: HubUser | None = None

    @property
    def signed_in(self) -> bool:
        return self.user_id is not None

    @property
    def servers(self) -> tuple[HubServer, ...]:
        user = self.user
        return () if user is None else user.servers

    @property
    def superadmin(self) -> bool:
        user = self.user
        return user is not None and user.superadmin

    # ── signing in and out ─────────────────────────────────────────────────
    def sign_in(
        self, open_url: Callable[[str], object], cancelled: threading.Event | None = None
    ) -> HubUser:
        """Blocks until the browser comes back, up to 5 minutes, or ``cancelled`` is set."""
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        state = secrets.token_urlsafe(32)
        with LoopbackListener(state) as listener:
            query = urlencode(
                {
                    "redirect_port": listener.address[1],
                    "code_challenge": challenge.rstrip(b"=").decode(),
                    "code_challenge_method": "S256",
                    "state": state,
                }
            )
            if open_url(f"{self._base_url}/auth/start?{query}") is False:
                raise HubError(0, SIGN_IN_FAILED, "Could not open your browser.")
            code, returned_state = listener.wait(cancelled or threading.Event())
        if not code or not hmac.compare_digest(returned_state.encode(), state.encode()):
            raise HubError(0, SIGN_IN_FAILED, "The sign-in reply was not valid. Try again.")
        body = {"grant_type": "authorization_code", "code": code, "code_verifier": verifier}
        with self._lock:
            response = self._send("POST", "/auth/token", json=body)
            self.server = None
            return self._adopt(response)

    def sign_out(self) -> None:
        """Always signs out here, also when the hub cannot be told."""
        with self._lock:
            try:
                token = self._store.load(self.user_id) if self.user_id else None
            except HubError as exc:
                LOGGER.warning("%s", exc.detail)
                token = None
            self._forget()
            if token is not None:
                self._revoke(token)

    # ── tokens ─────────────────────────────────────────────────────────────
    def access_token(self) -> str:
        with self._lock:
            left = self._access_until - self._clock()
            if self._access_token is None or left < REFRESH_BELOW_SECONDS:
                try:
                    self._refresh()
                except HubError:
                    # A short hub or Discord outage must not stop a token that still works.
                    if self._access_token is None or self._access_until <= self._clock():
                        raise
            assert self._access_token is not None
            return self._access_token

    def resume(self) -> None:
        """Start-up: refresh the remembered sign-in, or forget it if its token is gone."""
        with self._lock:
            if self.user_id is None:
                return
            if self._store.load(self.user_id) is None:
                self._forget()
                return
            self._refresh()

    def switch_server(self, server_id: str) -> HubUser:
        """Act on another Discord server from now on.

        If that server is refused, the user stays signed in on their default server and
        the refusal is raised.
        """
        with self._lock:
            before = self.server
            self.server = server_id
            try:
                refused = self._refresh()
            except HubError:
                self.server = before if self.signed_in else None
                raise
            if refused is not None:
                raise refused
            assert self.user is not None
            return self.user

    def _refresh(self) -> HubError | None:
        """New token pair. Returns the refusal if the chosen server had to be dropped."""
        token = self._store.load(self.user_id) if self.user_id else None
        if token is None:
            self._forget()
            raise HubError(0, NOT_SIGNED_IN, "You are not signed in to the hub.")
        refused: HubError | None = None
        try:
            try:
                response = self._send("POST", "/auth/refresh", json=self._refresh_body(token))
            except HubError as exc:
                if exc.code != "not_permitted" or self.server is None:
                    raise
                # The refresh token is still valid (contract §3.4).
                refused, self.server = exc, None
                response = self._send("POST", "/auth/refresh", json=self._refresh_body(token))
        except HubError as exc:
            if exc.code in ("gate_refused", "token_invalid"):
                self._forget()
                self.on_signed_out(
                    exc.detail
                    if exc.code == "gate_refused"
                    else "You were signed out. Sign in again."
                )
            raise
        self._adopt(response)
        return refused

    def _refresh_body(self, token: str) -> dict[str, str]:
        body = {"refresh_token": token}
        if self.server is not None:
            body["server"] = self.server
        return body

    def _adopt(self, response: httpx.Response) -> HubUser:
        try:
            pair = response.json()
            raw = pair["user"]
            user = HubUser(
                id=str(raw["id"]),
                name=str(raw["name"]),
                server=str(raw["server"]),
                tier=str(raw["tier"]),
                scopes=tuple(raw["scopes"]),
                servers=tuple(HubServer(str(s["id"]), str(s["name"])) for s in raw["servers"]),
                superadmin=raw["superadmin"] is True,
            )
            access, refresh = str(pair["access_token"]), str(pair["refresh_token"])
            lifetime = float(pair["access_expires_at"]) - _sent_at(response)
        except (ValueError, KeyError, TypeError):
            raise _bad_response(response) from None
        try:
            self._store.save(user.id, refresh)
        except HubError:
            # Without the stored token the sign-in cannot last; end it cleanly.
            self._revoke(refresh)
            self._forget()
            raise
        self._access_token = access
        self._access_until = self._clock() + lifetime
        self.user, self.user_id, self.user_name = user, user.id, user.name
        return user

    def _forget(self) -> None:
        user_id = self.user_id
        self._access_token, self._access_until = None, 0.0
        self.user = self.user_id = self.user_name = self.server = None
        if user_id is not None:
            try:
                self._store.delete(user_id)
            except HubError as exc:
                LOGGER.warning("%s", exc.detail)

    def _revoke(self, refresh_token: str) -> None:
        try:
            self._send("POST", "/auth/revoke", json={"refresh_token": refresh_token})
        except HubError as exc:
            LOGGER.warning("The hub was not told about the sign-out: %s", exc.code)

    # ── requests ───────────────────────────────────────────────────────────
    def me(self) -> dict[str, Any]:
        return self.request("GET", "/me")

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """The JSON reply to an authorized call; ``path`` is relative to ``/hub``."""
        headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {self.access_token()}"}
        response = self._send(method, path, headers=headers, **kwargs)
        try:
            return response.json()
        except ValueError:
            raise _bad_response(response) from None

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self._http.request(method, f"{self._base_url}{path}", **kwargs)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            # The text names the cause: a certificate, a name not found, a timeout.
            LOGGER.warning("Hub call %s %s failed: %s: %s", method, path, type(exc).__name__, exc)
            raise HubError(0, UNREACHABLE, "Could not reach the hub.") from None
        if response.is_success:
            return response
        raise _error_of(response)

    @contextmanager
    def stream(self, path: str) -> Iterator[httpx.Response]:
        """An authorized streaming ``GET``; the body is read as it arrives."""
        url = f"{self._base_url}{path}"
        headers = {"Authorization": f"Bearer {self.access_token()}"}
        timeout = httpx.Timeout(10, read=STREAM_READ_TIMEOUT)
        try:
            with self._http.stream("GET", url, headers=headers, timeout=timeout) as response:
                if not response.is_success:
                    response.read()
                    raise _error_of(response)
                yield response
        except httpx.HTTPError as exc:
            LOGGER.warning("Hub stream %s failed: %s", path, type(exc).__name__)
            raise HubError(0, UNREACHABLE, "Could not reach the hub.") from None


def _error_of(response: httpx.Response) -> HubError:
    try:
        body = response.json()
        extra = {k: v for k, v in body.items() if k not in ("ok", "error", "detail")}
        return HubError(response.status_code, str(body["error"]), str(body["detail"]), extra)
    except (ValueError, KeyError, TypeError, AttributeError):
        return _bad_response(response)


def _bad_response(response: httpx.Response) -> HubError:
    return HubError(
        response.status_code,
        BAD_RESPONSE,
        f"The hub gave an unexpected answer (HTTP {response.status_code}).",
    )


def _sent_at(response: httpx.Response) -> float:
    """When the hub answered, by its own clock: this PC's clock may be wrong."""
    try:
        return parsedate_to_datetime(response.headers["Date"]).timestamp()
    except (KeyError, ValueError, TypeError):
        return time.time()
