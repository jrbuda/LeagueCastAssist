"""The hub's calls to Discord (contract §2.1, §2.3).

The user's Discord access token is used once to read their id and name and is
then dropped; it is never stored or logged.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from .config import Settings

API = "https://discord.com/api/v10"
AUTHORIZE_URL = "https://discord.com/oauth2/authorize"


class DiscordError(Exception):
    """Discord refused or failed a call; the message is safe to log."""


@dataclass(frozen=True)
class DiscordUser:
    id: str
    name: str


@dataclass(frozen=True)
class Member:
    name: str
    roles: list[str]


class DiscordClient:
    def __init__(self, settings: Settings, http: httpx.Client) -> None:
        self.settings = settings
        self.http = http

    def authorize_url(self, state: str) -> str:
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.settings.discord_client_id,
                "scope": "identify",
                "redirect_uri": self.settings.discord_redirect_uri,
                "state": state,
            }
        )
        return f"{AUTHORIZE_URL}?{query}"

    def user_from_code(self, code: str) -> DiscordUser:
        """Exchange the OAuth code, read the user, and drop the Discord token."""
        try:
            resp = self.http.post(
                f"{API}/oauth2/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.settings.discord_redirect_uri,
                },
                auth=(self.settings.discord_client_id, self.settings.discord_client_secret),
            )
        except httpx.HTTPError as exc:
            raise DiscordError(f"token exchange failed: {type(exc).__name__}") from None
        if resp.status_code != 200:
            raise DiscordError(f"token exchange returned {resp.status_code}")
        access = resp.json().get("access_token")
        if not isinstance(access, str) or not access:
            raise DiscordError("token exchange returned no access token")
        try:
            me = self.http.get(f"{API}/users/@me", headers={"Authorization": f"Bearer {access}"})
        except httpx.HTTPError as exc:
            raise DiscordError(f"user lookup failed: {type(exc).__name__}") from None
        finally:
            del access
        if me.status_code != 200:
            raise DiscordError(f"user lookup returned {me.status_code}")
        data = me.json()
        user_id = str(data.get("id", ""))
        if not user_id.isdigit():
            raise DiscordError("user lookup returned no id")
        name = data.get("global_name") or data.get("username") or user_id
        return DiscordUser(id=user_id, name=str(name))

    def member(self, user_id: str, guild_id: str) -> Member | None:
        """The user's name and role ids in that server, or ``None`` if not a member."""
        try:
            resp = self.http.get(
                f"{API}/guilds/{guild_id}/members/{user_id}",
                headers={"Authorization": f"Bot {self.settings.discord_bot_token}"},
            )
        except httpx.HTTPError as exc:
            raise DiscordError(f"member lookup failed: {type(exc).__name__}") from None
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise DiscordError(f"member lookup returned {resp.status_code}")
        data = resp.json()
        user = data.get("user") or {}
        name = user.get("global_name") or user.get("username") or user_id
        return Member(name=str(name), roles=[str(role) for role in data.get("roles", [])])

    def guild_name(self, guild_id: str) -> str:
        try:
            resp = self.http.get(
                f"{API}/guilds/{guild_id}",
                headers={"Authorization": f"Bot {self.settings.discord_bot_token}"},
            )
        except httpx.HTTPError as exc:
            raise DiscordError(f"server lookup failed: {type(exc).__name__}") from None
        if resp.status_code != 200:
            raise DiscordError(f"server lookup returned {resp.status_code}")
        return str(resp.json().get("name", ""))

    def guild_roles(self) -> list[dict[str, str]]:
        """The hub guild's roles, highest first, without ``@everyone``."""
        guild_id = self.settings.discord_guild_id
        try:
            resp = self.http.get(
                f"{API}/guilds/{guild_id}/roles",
                headers={"Authorization": f"Bot {self.settings.discord_bot_token}"},
            )
        except httpx.HTTPError as exc:
            raise DiscordError(f"role lookup failed: {type(exc).__name__}") from None
        if resp.status_code != 200:
            raise DiscordError(f"role lookup returned {resp.status_code}")
        # Discord never lists @everyone (id = guild id) on a member, so a tier on it
        # would do nothing.
        roles = [role for role in resp.json() if str(role["id"]) != guild_id]
        roles.sort(key=lambda role: role.get("position", 0), reverse=True)
        return [{"id": str(role["id"]), "name": str(role.get("name", ""))} for role in roles]
