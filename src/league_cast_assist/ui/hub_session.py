"""Runs the hub client off the UI thread, one operation at a time."""

from __future__ import annotations

import logging
import threading
import webbrowser
from collections.abc import Callable

from PySide6.QtCore import QObject, QThread, Signal

from league_cast_assist.hub.client import HubClient
from league_cast_assist.hub.errors import SIGN_IN_CANCELLED, HubError

LOGGER = logging.getLogger(__name__)


class _HubCall(QThread):
    def __init__(self, call: Callable[[], object]) -> None:
        super().__init__()
        self._call = call
        self.error = ""

    def run(self) -> None:
        try:
            self._call()
        except HubError as exc:
            if exc.code != SIGN_IN_CANCELLED:
                LOGGER.warning("Hub: %s (%s)", exc.detail, exc.code)
                self.error = exc.detail
        except Exception:  # noqa: BLE001
            LOGGER.exception("Hub call failed")
            self.error = "Something went wrong. See the log for details."


class HubSession(QObject):
    """``changed`` follows every start and end of an operation."""

    changed = Signal()

    def __init__(self, client: HubClient, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.client = client
        self.error = ""
        self.signing_in = False
        self.worker: _HubCall | None = None
        self._cancelled = threading.Event()

    @property
    def busy(self) -> bool:
        return self.worker is not None

    def sign_in(self) -> None:
        cancelled = threading.Event()  # a new one each time, so a late cancel hits nothing
        if self._start(
            lambda: self.client.sign_in(webbrowser.open, cancelled), signing_in=True
        ):
            self._cancelled = cancelled

    def cancel_sign_in(self) -> None:
        self._cancelled.set()

    def sign_out(self) -> None:
        self._start(self.client.sign_out)

    def switch_server(self, server_id: str) -> None:
        self._start(lambda: self.client.switch_server(server_id))

    def resume(self) -> None:
        self._start(self.client.resume)

    def _start(self, call: Callable[[], object], signing_in: bool = False) -> bool:
        if self.busy:
            return False
        self.error = ""
        self.signing_in = signing_in
        self.worker = _HubCall(call)
        self.worker.finished.connect(self._done)
        self.worker.start()
        self.changed.emit()
        return True

    def _done(self) -> None:
        worker = self.worker
        if worker is None:
            return
        worker.wait()  # `finished` comes just before the thread really ends
        self.error = worker.error
        self.signing_in = False
        self.worker = None
        worker.deleteLater()
        self.changed.emit()
