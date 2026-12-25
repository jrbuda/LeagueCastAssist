"""Threads that outlive whoever started them."""

from __future__ import annotations

from typing import ClassVar

from PySide6.QtCore import QObject, QThread


class KeptThread(QThread):
    """Stays alive until it has really ended.

    Qt ends the whole program when the object of a running thread goes away. Its owner
    may be a page that is closed meanwhile, or let go of it when the work is done, which is
    a moment before the thread ends.
    """

    _running: ClassVar[set[KeptThread]] = set()

    def __init__(self) -> None:
        super().__init__()
        self._worker: QObject | None = None
        self.finished.connect(self._ended)

    def carry(self, worker: QObject) -> None:
        """Runs ``worker.run`` here, until its ``finished``.

        The worker is kept as long as the thread. With ``deleteLater`` two threads would
        delete it at once: this one, and the one that lets go of it.
        """
        self._worker = worker
        worker.moveToThread(self)
        self.started.connect(worker.run)
        worker.finished.connect(self.quit)

    def start(self, *args) -> None:  # noqa: ANN002
        self._running.add(self)
        super().start(*args)

    def _ended(self) -> None:
        self.wait()  # `finished` comes just before the thread really ends
        self._running.discard(self)

    @classmethod
    def wait_for_all(cls, milliseconds: int) -> None:
        """When LCA ends, and nobody hears ``finished`` any more."""
        for thread in tuple(cls._running):
            thread.wait(milliseconds)
