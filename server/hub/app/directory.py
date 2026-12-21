"""Discord server, role and user names, read by the bot and cached (contract §3.4, §4.3)."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from .discord_api import DiscordClient, DiscordError

log = logging.getLogger("lca.hub")

CACHE_SECONDS = 5 * 60


class Directory:
    def __init__(self, discord: DiscordClient, clock: Callable[[], float]) -> None:
        self.discord = discord
        self.clock = clock
        self._lock = threading.Lock()
        self._roles: tuple[float, list[dict[str, str]]] | None = None
        self._names: dict[tuple[str, str], tuple[float, str]] = {}
        self._servers: dict[str, tuple[float, str]] = {}

    def server_name(self, server: str) -> str:
        """The server's name; the last known one, or its id, while Discord does not answer."""
        now = self.clock()
        with self._lock:
            hit = self._servers.get(server)
        if hit is not None and now - hit[0] < CACHE_SECONDS:
            return hit[1]
        try:
            name = self.discord.guild_name(server) or server
        except DiscordError as exc:
            log.warning("server name unavailable: %s", exc)
            name = hit[1] if hit is not None else server
        with self._lock:
            self._servers[server] = (now, name)
        return name

    def roles(self) -> list[dict[str, str]]:
        """The guild's roles as ``{"id", "name"}``. ``DiscordError`` propagates."""
        now = self.clock()
        with self._lock:
            hit = self._roles
        if hit is not None and now - hit[0] < CACHE_SECONDS:
            return hit[1]
        roles = self.discord.guild_roles()
        with self._lock:
            self._roles = (now, roles)
        return roles

    def role_names(self) -> dict[str, str]:
        """Role id -> name, or an empty dict while Discord does not answer."""
        try:
            return {role["id"]: role["name"] for role in self.roles()}
        except DiscordError as exc:
            log.warning("role names unavailable: %s", exc)
            return {}

    def user_names(self, user_ids: list[str], server: str) -> dict[str, str]:
        """User id -> name on that server. Users who left, or could not be looked up, are empty."""
        now = self.clock()
        names: dict[str, str] = {}
        down = False
        for user_id in user_ids:
            with self._lock:
                hit = self._names.get((server, user_id))
            if hit is not None and now - hit[0] < CACHE_SECONDS:
                names[user_id] = hit[1]
                continue
            names[user_id] = ""
            if down:
                continue
            try:
                member = self.discord.member(user_id, server)
            except DiscordError as exc:
                # One failure ends the lookups: each could otherwise wait for a timeout.
                log.warning("user names unavailable: %s", exc)
                down = True
                continue
            names[user_id] = member.name if member is not None else ""
            with self._lock:
                self._names[(server, user_id)] = (now, names[user_id])
        return names
