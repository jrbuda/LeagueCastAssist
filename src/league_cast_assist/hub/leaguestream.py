"""The LeagueStream portal's API, called with hub tokens (contract §11.3). No Qt."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from league_cast_assist.hub.claims import ClaimSession
from league_cast_assist.hub.client import HubClient
from league_cast_assist.hub.errors import BAD_RESPONSE, UNREACHABLE, HubError
from league_cast_assist.net import options

SERVICE = "leaguestream"
BASE_URL = "https://lca.budaslounge.com/producer"

READ_TIMEOUT = 15.0
CONTROL_TIMEOUT = 90.0  # stopping waits for the node to leave its game


class LeagueStreamClient:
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
    def state(self) -> dict[str, Any]:
        """``nodes``, ``solo`` (one short entry per autostream) and ``restream``."""
        state = self._read("/api/state")
        if not isinstance(state.get("nodes"), list) or not isinstance(state.get("solo"), list):
            raise _unexpected(200)
        return state

    def nodes(self) -> dict[str, Any]:
        return self._read("/api/nodes")

    def restream(self) -> dict[str, Any]:
        """``paths``: what the media server receives."""
        return self._read("/api/restream")

    def solo(self) -> dict[str, Any]:
        """``sessions``: every channel's current or last autostream, in full."""
        solo = self._read("/api/solo")
        if not isinstance(solo.get("sessions"), list):
            raise _unexpected(200)
        return solo

    def friends(self, node: str) -> list[str]:
        """The players on a node's friends list, as Name#TAG."""
        friends = self._read(f"/api/nodes/{quote(node, safe='')}/friends").get("friends")
        if not isinstance(friends, list):
            raise _unexpected(200)
        return [str(friend.get("name") or "") for friend in friends]

    def recovery(self, node: str) -> dict[str, Any] | None:
        """A node's last recovery: ``action``, ``phase`` and ``message``."""
        return self._read(f"/api/nodes/{quote(node, safe='')}/recover").get("recovery")

    def threeview(self) -> dict[str, Any]:
        """The three-lane view: ``nodes``, ``roster`` and ``view``."""
        view = self._read("/api/threeview")
        if not isinstance(view.get("nodes"), list):
            raise _unexpected(200)
        return view

    def feed(self) -> dict[str, Any]:
        """The stitched feed (``program``) and ``authorization``, which is a secret."""
        feed = self._read("/api/feed")
        program, secret = feed.get("program"), feed.get("authorization")
        if not isinstance(program, dict) or not program.get("whep_url") or not secret:
            raise _unexpected(200)
        return feed

    # ── acting (claim token) ───────────────────────────────────────────────
    def control(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        token = self._claims.token_for(SERVICE)
        if token is None:
            raise HubError(0, "not_claimed", "Claim it on the Claim tab first.")
        return self._send("POST", f"/api/control/{action}", token, CONTROL_TIMEOUT, json=body)

    # ── requests ───────────────────────────────────────────────────────────
    def _read(self, path: str) -> dict[str, Any]:
        return self._send("GET", path, self._hub.access_token(), READ_TIMEOUT)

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
            raise HubError(0, UNREACHABLE, "Could not reach LeagueStream.") from None
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise _unexpected(response.status_code)
        if response.is_success and body.get("ok") is not False:  # some reads have no `ok`
            return body
        try:
            code, detail = str(body["error"]), str(body["detail"])
        except KeyError:
            raise _unexpected(response.status_code) from None
        extra = {k: v for k, v in body.items() if k not in ("ok", "error", "detail")}
        raise HubError(response.status_code, code, detail, extra)


def _unexpected(status: int) -> HubError:
    if status in (502, 503, 504):  # Cloudflare puts its own page over the server's explanation
        return HubError(status, UNREACHABLE, "The stream server is off or still starting.")
    return HubError(
        status, BAD_RESPONSE, f"LeagueStream gave an unexpected answer (HTTP {status})."
    )
