"""Publishes the roster of the claimed channel to the overlay relay (contract §11.2). No Qt."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from league_cast_assist.hub.claims import ClaimSession
from league_cast_assist.hub.errors import BAD_RESPONSE, UNREACHABLE, HubError
from league_cast_assist.net import options
from league_cast_assist.overlay.normalize import DISCONNECTED, normalize, roles_known

LOGGER = logging.getLogger(__name__)

SERVICE = "overlay"
BASE_URL = "https://overlay.budaslounge.com"

EVERY = 5.0  # the relay calls a channel stale after 15 s without a publish
BACKOFF = (5.0, 10.0, 20.0, 30.0)  # after the first, second, ... failure in a row
TIMEOUT = 5.0
TICK = 0.5
GAME_LOST_AFTER = 10.0


class LiveGame:
    """The newest ``allgamedata``, handed over by the thread that polls the game client."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._latest: tuple[float, dict[str, Any]] | None = None

    def update(self, all_game_data: dict[str, Any]) -> None:
        self._latest = (self._clock(), all_game_data)

    def newest(self) -> tuple[float, dict[str, Any]] | None:
        """How many seconds old it is, and the data; None once the game is gone."""
        latest = self._latest
        if latest is None or self._clock() - latest[0] > GAME_LOST_AFTER:
            return None
        return self._clock() - latest[0], latest[1]

    def roster(self) -> dict[str, Any]:
        """What to publish now. One missed poll does not end the game; ten seconds do."""
        latest = self._latest
        if latest is None or self._clock() - latest[0] > GAME_LOST_AFTER:
            return DISCONNECTED
        return normalize(latest[1])


@dataclass(frozen=True)
class Published:
    """How the last publish went. ``error`` is empty when the relay took it."""

    at: datetime
    channel: str
    in_game: bool
    error: str = ""
    order_known: bool = True  # False: the game did not say who plays which role


class OverlayPublisher:
    """``on_change`` is called, from the publisher's thread, after every publish and stop."""

    def __init__(
        self,
        claims: ClaimSession,
        game: LiveGame,
        on_change: Callable[[], object] | None = None,
        *,
        base_url: str = BASE_URL,
        http: httpx.Client | None = None,
        clock: Callable[[], float] = time.monotonic,
        start_thread: bool = True,
    ) -> None:
        self._claims = claims
        self._game = game
        self._on_change = on_change or (lambda: None)
        self._base_url = base_url.rstrip("/")
        self._http = http or httpx.Client(**options())
        self._clock = clock
        self.last: Published | None = None
        self._channel: str | None = None  # published to at the moment
        self._next_at = 0.0
        self._failures = 0
        self._stop = threading.Event()
        if start_thread:
            threading.Thread(target=self._run, name="overlay-publish", daemon=True).start()

    @property
    def channel(self) -> str | None:
        """The channel whose overlay this LCA holds, if any."""
        claim = self._claims.claim
        channel = claim["channel"] if claim else None
        return channel if channel and self._claims.holds(f"{SERVICE}:{channel}") else None

    def close(self) -> None:
        self._stop.set()

    def tick(self) -> None:
        """One step of the schedule; the thread calls this twice a second."""
        channel = self.channel
        token = self._claims.token_for(SERVICE) if channel else None
        if channel != self._channel:
            self._channel, self._next_at, self._failures = channel, 0.0, 0
            self.last = None
            self._on_change()
        now = self._clock()
        if channel is None or now < self._next_at:
            return

        roster = self._game.roster()
        error = ""
        try:
            if token is None:
                raise HubError(0, "not_claimed", "The hub gave no key for the overlay.")
            self._publish(channel, token, roster)
        except HubError as exc:
            error = exc.detail
            wait = BACKOFF[min(self._failures, len(BACKOFF) - 1)]
            self._failures += 1
            self._next_at = self._clock() + wait
            if self.last is None or self.last.error != error:
                LOGGER.warning("Overlay publish failed: %s (%s)", exc.detail, exc.code)
        else:
            if self._failures:
                LOGGER.info("Overlay publishing works again")
            self._failures = 0
            self._next_at = now + EVERY
        self.last = Published(
            datetime.now(), channel, bool(roster["connected"]), error, roles_known(roster)
        )
        self._on_change()

    def health(self, channel: str) -> dict[str, Any] | None:
        """The relay's entry for the channel, or None if nothing was ever published to it."""
        body = self._send("GET", "/api/health")
        channels = body.get("channels")
        if not isinstance(channels, list):
            raise _unexpected(200)
        return next((c for c in channels if c.get("channel") == channel), None)

    def _publish(self, channel: str, token: str, roster: dict[str, Any]) -> None:
        self._send(
            "POST",
            "/api/publish",
            params={"channel": channel},
            headers={"Authorization": f"Bearer {token}"},
            json=roster,
        )

    def _send(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = self._http.request(
                method, f"{self._base_url}{path}", timeout=TIMEOUT, **kwargs
            )
        except (httpx.HTTPError, httpx.InvalidURL):
            raise HubError(0, UNREACHABLE, "Could not reach the overlay relay.") from None
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            if response.is_success and body.get("ok") is True:
                return body
            if "error" in body and "detail" in body:
                raise HubError(response.status_code, str(body["error"]), str(body["detail"]))
        raise _unexpected(response.status_code)

    def _run(self) -> None:
        while not self._stop.wait(TICK):
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                LOGGER.exception("Overlay publish loop failed")
                self._next_at = self._clock() + EVERY


def _unexpected(status: int) -> HubError:
    return HubError(
        status, BAD_RESPONSE, f"The overlay relay gave an unexpected answer (HTTP {status})."
    )
