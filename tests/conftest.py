from __future__ import annotations

import gc
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


@pytest.fixture(scope="session")
def qapp():  # noqa: ANN201
    app = QApplication.instance() or QApplication([])
    yield app


# A finished test leaves its widgets in reference cycles. Python collects those on whichever
# thread happens to allocate next, and a widget destroyed on a worker thread crashes Qt.
gc.disable()


@pytest.fixture(autouse=True)
def _collect_on_the_main_thread(request):  # noqa: ANN001, ANN202
    yield
    if "qapp" in request.fixturenames:
        gc.collect()
