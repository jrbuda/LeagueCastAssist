"""The VoiceBots panel's API, called with hub tokens (contract §11.1). No Qt.

The token names the Discord server, so no request here does.
"""

from __future__ import annotations

from typing import Any

import httpx

from league_cast_assist.hub.claims import ClaimSession
from league_cast_assist.hub.client import HubClient
from league_cast_assist.hub.errors import BAD_RESPONSE, UNREACHABLE, HubError
from league_cast_assist.net import options

SERVICE = "voicebots"
BASE_URL = "https://voicebots.budaslounge.com"

# What the panel accepts, in whole seconds.
MIN_DELAY = 5
MAX_DELAY = 3600

STATUS_TIMEOUT = 10.0
CHANNELS_TIMEOUT = 25.0  # the panel signs a bot in to Discord to list them
ACTION_TIMEOUT = 60.0  # starting every relay takes the panel a while


class VoiceBotsClient:
    """Safe to use from several threads. Every failure is a ``HubError``."""

    def __init__(
        self,
        hub: HubClient,
        claims: ClaimSession,
        base_url: str = BASE_URL,
        http: httpx.Client | None = None,
    ) -> None:
        self._hub = hub
        self._claims = claims
        self._base_url = base_url.rstrip("/")
        self._http = http or httpx.Client(**options())

    # ── reading (access token) ─────────────────────────────────────────────
    def status(self) -> dict[str, Any]:
        """``relays`` holds one entry per relay pair of the server."""
        status = self._read("/api/status", STATUS_TIMEOUT).get("status")
        if not isinstance(status, dict) or not isinstance(status.get("relays"), list):
            raise _unexpected(200)
        return status

    def channels(self) -> list[dict[str, Any]]:
        channels = self._read("/api/channels", CHANNELS_TIMEOUT).get("channels")
        if not isinstance(channels, list):
            raise _unexpected(200)
        return channels

    # ── acting (claim token) ───────────────────────────────────────────────
    def start(self, relay: str) -> dict[str, Any]:
        return self._act("/api/start", {"relay": relay})

    def stop(self, relay: str) -> dict[str, Any]:
        return self._act("/api/stop", {"relay": relay})

    def start_all(self) -> dict[str, Any]:
        return self._act("/api/start-all", {})

    def stop_all(self) -> dict[str, Any]:
        return self._act("/api/stop-all", {})

    def mute(self, relay: str) -> dict[str, Any]:
        return self._act("/api/mute", {"relay": relay})

    def unmute(self, relay: str) -> dict[str, Any]:
        return self._act("/api/unmute", {"relay": relay})

    def reset(self, relay: str) -> dict[str, Any]:
        """Throws away the audio waiting to be played."""
        return self._act("/api/reset", {"relay": relay})

    def set_delay(self, seconds: int, relay: str | None = None) -> dict[str, Any]:
        """For every relay of the server, or just one."""
        target = {"scope": "all"} if relay is None else {"relay": relay}
        return self._act("/api/delay", {"seconds": seconds, **target})

    def sync_clocks(self, live: int, spectator: int) -> dict[str, Any]:
        """Shares both readings and sets every relay's delay to their difference.

        ``/api/clocks`` would only share them; the casters' delay would stay as it was.
        """
        body = {"liveSeconds": live, "spectatorSeconds": spectator, "scope": "all"}
        return self._act("/api/delay", body)

    def clear_clocks(self) -> dict[str, Any]:
        """Forgets the shared readings. The delay stays."""
        return self._act("/api/clocks/clear", {})

    def set_channels(
        self, relay: str, team: dict[str, str], endpoint: dict[str, str]
    ) -> dict[str, Any]:
        """``team`` is listened to and ``endpoint`` played into; each is ``{id, name}``.

        The panel refuses this while the relay runs.
        """
        body = {"relay": relay, "team": team, "endpoint": endpoint}
        return self._act("/api/channels", body)

    def set_agc(self, relay: str, enabled: bool) -> dict[str, Any]:
        """Takes effect when the relay next starts."""
        return self._act("/api/agc", {"relay": relay, "enabled": enabled})

    # ── requests ───────────────────────────────────────────────────────────
    def _read(self, path: str, timeout: float) -> dict[str, Any]:
        return self._send("GET", path, self._hub.access_token(), timeout)

    def _act(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        token = self._claims.token_for(SERVICE)
        if token is None:
            raise HubError(0, "not_claimed", "Claim the VoiceBots first.")
        return self._send("POST", path, token, ACTION_TIMEOUT, json=body)

    def _send(
        self, method: str, path: str, token: str, timeout: float, **kwargs: Any
    ) -> dict[str, Any]:
        try:
            response = self._http.request(
                method,
                f"{self._base_url}{path}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=httpx.Timeout(timeout, connect=10),
                **kwargs,
            )
        except (httpx.HTTPError, httpx.InvalidURL):
            raise HubError(0, UNREACHABLE, "Could not reach the VoiceBots panel.") from None
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise _unexpected(response.status_code)
        # A group action answers for each relay, with HTTP 200 also when one refused; Stop all
        # even says `ok` then.
        results = body.get("results")
        refusals = _refusals(results) if isinstance(results, list) else ""
        if response.is_success and body.get("ok") is True and not refusals:
            return body
        extra = {k: v for k, v in body.items() if k not in ("ok", "error", "detail")}
        if isinstance(results, list):
            detail = refusals or str(body.get("error") or "Not every relay took it.")
            raise HubError(response.status_code, "service_busy", detail, extra)
        try:
            code, detail = str(body["error"]), str(body["detail"])
        except KeyError:
            raise _unexpected(response.status_code) from None
        raise HubError(response.status_code, code, detail, extra)


def _refusals(results: list[Any]) -> str:
    lines = []
    for entry in results:
        # Start all nests each relay's answer in `result`; the delay does not.
        answer = entry.get("result") or entry
        if answer.get("ok") is False:
            name = entry.get("label") or entry.get("relay")
            lines.append(f"{name}: {answer.get('error') or 'did not take it'}")
    return "\n".join(lines)


def _unexpected(status: int) -> HubError:
    return HubError(
        status, BAD_RESPONSE, f"The VoiceBots panel gave an unexpected answer (HTTP {status})."
    )
