from __future__ import annotations

import time

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from league_cast_assist.ui import workers
from league_cast_assist.ui.threads import KeptThread


@pytest.fixture
def qapp():  # noqa: ANN201
    return QApplication.instance() or QApplication([])


def until(qapp, done) -> None:  # noqa: ANN001
    end = time.monotonic() + 5
    while not done() and time.monotonic() < end:
        qapp.processEvents()
        time.sleep(0.005)
    assert done()


class Slow(KeptThread):
    reported = Signal()

    def run(self) -> None:
        self.reported.emit()
        time.sleep(0.3)  # still ends after it told its owner that the work is done


def test_a_thread_may_be_let_go_of_before_it_ends(qapp) -> None:
    """Without KeptThread this ends the whole test run, as it did with LCA."""

    class Owner(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.thread_: Slow | None = Slow()
            self.thread_.reported.connect(self.let_go)
            self.thread_.start()

        def let_go(self) -> None:
            self.thread_ = None

    owner = Owner()
    until(qapp, lambda: owner.thread_ is None)
    assert any(isinstance(thread, Slow) for thread in KeptThread._running)
    until(qapp, lambda: not any(isinstance(t, Slow) for t in KeptThread._running))


def test_lca_waits_for_them_when_it_ends(qapp) -> None:
    thread = Slow()
    thread.start()
    KeptThread.wait_for_all(3000)
    assert thread.isFinished()
    until(qapp, lambda: thread not in KeptThread._running)


def test_every_worker_uses_it() -> None:
    thread, _worker = workers.start_release_notes_worker("0.0.0")
    assert isinstance(thread, KeptThread)
    with open(workers.__file__, encoding="utf-8") as source:
        text = source.read()
    assert "QThread()" not in text and "deleteLater" not in text


def test_many_short_workers_come_and_go(qapp) -> None:
    class Worker(QObject):
        finished = Signal()

        def run(self) -> None:
            self.finished.emit()

    class Owner(QObject):
        lives = 0

        def go(self) -> None:
            self.thread_, self.worker = KeptThread(), Worker()
            self.thread_.carry(self.worker)
            self.worker.finished.connect(self.done)
            self.thread_.start()

        def done(self) -> None:
            self.thread_ = self.worker = None
            self.lives += 1
            if self.lives < 25:
                self.go()

    owners = [Owner() for _ in range(8)]
    for owner in owners:
        owner.go()
    until(qapp, lambda: all(owner.lives == 25 for owner in owners))
    until(qapp, lambda: not KeptThread._running)
