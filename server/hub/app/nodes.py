"""The POV nodes, read from the orchestrator every 60 s (contract §5.3).

A node that disappears is only marked unavailable, so a live claim keeps it. While
the orchestrator does not answer, the last list stays and ``nodes_stale_since``
holds the time of the first failed poll.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

import httpx

from .config import Settings
from .db import Database

log = logging.getLogger("lca.hub")

POLL_EVERY = 60.0
POLL_TIMEOUT = 5.0


class BadAnswer(Exception):
    """An answer that is not a node list. The text is safe to log."""


class NodeList:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        http: httpx.Client,
        clock: Callable[[], float],
        on_change: Callable[[], None] = lambda: None,
        may_be_off: Callable[[], bool] = lambda: False,
    ) -> None:
        self.db = db
        self.settings = settings
        self.http = http
        self.clock = clock
        self.on_change = on_change
        self.may_be_off = may_be_off  # the hub itself keeps the machine off (§11.6)

    def _fetch(self) -> set[str]:
        response = self.http.get(
            self.settings.orchestrator_url + "/nodes",
            headers={"Authorization": f"Bearer {self.settings.orchestrator_read_token}"},
        )
        if response.status_code != 200:
            raise BadAnswer(f"HTTP {response.status_code}")
        try:
            return {
                str(node["name"])
                for node in response.json()["nodes"]
                if node["role"] == "pov" and node["enabled"] is True
            }
        except (ValueError, KeyError, TypeError):
            raise BadAnswer("not a node list") from None

    def poll(self) -> None:
        """Ask once and store the outcome."""
        try:
            names = self._fetch()
        except BadAnswer as exc:
            self._failed(str(exc))
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            # Only the kind of error: its text can quote the request, token included.
            self._failed(type(exc).__name__)
        else:
            self._store(names)

    def _failed(self, why: str) -> None:
        if self.may_be_off():
            return
        with self.db.lock:
            first = self.db.conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('nodes_stale_since', ?)",
                (str(int(self.clock())),),
            ).rowcount
        if first:
            log.warning("the orchestrator's node list is unavailable: %s", why)
            self.on_change()

    def _store(self, names: set[str]) -> None:
        now = int(self.clock())
        with self.db.lock:
            conn = self.db.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                before = {
                    row["name"]
                    for row in conn.execute("SELECT name FROM nodes WHERE available = 1")
                }
                conn.executemany(
                    "UPDATE nodes SET available = 0, updated_at = ? WHERE name = ?",
                    [(now, name) for name in before - names],
                )
                conn.executemany(
                    "INSERT INTO nodes(name, available, updated_at) VALUES(?, 1, ?) "
                    "ON CONFLICT(name) DO UPDATE SET available = 1, "
                    "updated_at = excluded.updated_at",
                    [(name, now) for name in names],
                )
                recovered = conn.execute(
                    "DELETE FROM meta WHERE key = 'nodes_stale_since'"
                ).rowcount
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        if names != before:
            log.info("nodes offered: %s", ", ".join(sorted(names)) or "none")
        if recovered or names != before:
            self.on_change()

    async def run(self) -> None:
        if not self.settings.orchestrator_read_token:
            log.warning("HUB_ORCHESTRATOR_READ_TOKEN is not set; the node list is not updated")
            return
        while True:
            try:
                await asyncio.to_thread(self.poll)
            except Exception as exc:
                log.error("node list update failed: %s", type(exc).__name__)
            await asyncio.sleep(POLL_EVERY)
