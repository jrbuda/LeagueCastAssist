"""Who holds what, live from ``GET /hub/resources/events`` (contract §6.2). No Qt."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from league_cast_assist.hub.client import HubClient
from league_cast_assist.hub.errors import NOT_SIGNED_IN, HubError

LOGGER = logging.getLogger(__name__)

RECONNECT_AFTER = 5.0


def parse_sse(lines: Iterable[str]) -> Iterator[tuple[str, str]]:
    """``(event, data)`` for each Server-Sent Event; comments and empty events are skipped."""
    event, data = "message", []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)


class ResourceWatcher:
    """Calls ``on_doc`` with each resource document until stopped; reconnects by itself."""

    def __init__(
        self,
        client: HubClient,
        on_doc: Callable[[dict[str, Any]], object],
        *,
        reconnect_after: float = RECONNECT_AFTER,
    ) -> None:
        self._client = client
        self._on_doc = on_doc
        self._reconnect_after = reconnect_after
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._response: Any = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="hub-resources", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        response = self._response
        if response is not None:
            try:
                response.close()  # ends a read that is waiting for the next event
            except Exception:  # noqa: BLE001
                pass

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._listen()
            except HubError as exc:
                if exc.code != NOT_SIGNED_IN:
                    LOGGER.info("Resource stream: %s", exc.code)
            except Exception:  # noqa: BLE001
                if not self._stop.is_set():
                    LOGGER.exception("Resource stream failed")
            self._stop.wait(self._reconnect_after)

    def _listen(self) -> None:
        with self._client.stream("/resources/events") as response:
            self._response = response
            try:
                for event, data in parse_sse(response.iter_lines()):
                    if self._stop.is_set():
                        return
                    if event == "resources":
                        self._on_doc(json.loads(data))
            finally:
                self._response = None
