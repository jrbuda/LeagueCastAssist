"""One LCA at a time: a second one would take over the claim of the first."""

from __future__ import annotations

import getpass
import sys

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

ANSWER_MS = 3000


def _name() -> str:
    # The program from the source folder may run beside the exe.
    kind = "exe" if getattr(sys, "frozen", False) else "source"
    return f"LeagueCastAssist-{kind}-{getpass.getuser()}"


class SingleInstance(QObject):
    """``first`` is False if LCA runs already; that one is then asked to show itself."""

    asked_to_show = Signal()

    def __init__(self, name: str | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        name = name or _name()
        self.other_answered = False
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        socket = QLocalSocket()
        socket.connectToServer(name)
        self.first = not socket.waitForConnected(500)
        if self.first:
            self._server.newConnection.connect(self._on_connection)
            # Without a server LCA works as before; only the second start is not noticed.
            self._server.listen(name)
        else:
            self.other_answered = socket.waitForReadyRead(ANSWER_MS)
            socket.abort()

    def _on_connection(self) -> None:
        while (socket := self._server.nextPendingConnection()) is not None:
            socket.disconnected.connect(socket.deleteLater)
            socket.write(b"ok")
            socket.flush()
            self.asked_to_show.emit()
