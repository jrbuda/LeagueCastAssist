"""Music sync needs the hub sign-in (contract §11.4)."""

# ruff: noqa: F811

from __future__ import annotations

import json

import pytest
from PySide6.QtCore import QObject, Signal
from test_hub_client import (  # noqa: F401 (fixtures)
    browser,
    client,
    clock,
    hub,
    ring,
    settle,
    window_parts,
)

from league_cast_assist.config import AppSettings
from league_cast_assist.ui import main_window
from league_cast_assist.ui.main_window import MainWindow


class Syncs:
    def __init__(self, monkeypatch) -> None:  # noqa: ANN001
        self.tokens: list[object] = []
        monkeypatch.setattr(main_window, "start_catalog_download_worker", self.start)

    def start(self, *_args, access_token=None, **_kw):  # noqa: ANN001, ANN002, ANN003, ANN202
        self.tokens.append(access_token)
        return _Thread(), _Worker()


class _Worker(QObject):
    progress_updated = Signal(str, int, int)
    sync_finished = Signal(object)
    failed = Signal(str)
    finished = Signal()

    def cancel(self) -> None: ...


class _Thread:
    def start(self) -> None: ...
    def isRunning(self) -> bool:  # noqa: N802
        return False
    def quit(self) -> None: ...
    def wait(self, *_a) -> bool:  # noqa: ANN002
        return True


@pytest.fixture
def window(qapp, window_parts):  # noqa: ANN001, ANN201
    window_parts.catalog.sync_on_launch = True
    built = MainWindow(window_parts, show_onboarding=False)
    yield built
    built.close()
    built.deleteLater()
    qapp.processEvents()


def test_signed_out_skips_sync_and_asks_to_sign_in(window, monkeypatch) -> None:  # noqa: ANN001
    syncs = Syncs(monkeypatch)
    window._start_launch_sync()
    window.sync_media_now()
    assert syncs.tokens == []
    assert not window._music_page._sign_in_bar.isHidden()


def test_signing_in_runs_the_waiting_sync_with_the_hub_token(window, monkeypatch) -> None:  # noqa: ANN001
    syncs = Syncs(monkeypatch)
    monkeypatch.setattr("league_cast_assist.ui.hub_session.webbrowser.open", browser)
    window._start_launch_sync()
    assert syncs.tokens == []
    window._hub.sign_in()
    settle(window._hub)  # the waiting sync starts as soon as sign-in ends
    assert syncs.tokens == [window._hub.client.access_token]
    assert window._music_page._sign_in_bar.isHidden()


def test_old_settings_with_a_token_load_and_save_without_it(tmp_path) -> None:  # noqa: ANN001
    old = {"catalog": {"base_url": "https://lca.budaslounge.com", "token": "LCA-old-value"}}
    settings = AppSettings.model_validate(old)
    saved = json.dumps(settings.model_dump(mode="json"))
    assert "LCA-old-value" not in saved and '"token"' not in saved
    assert settings.catalog.base_url == "https://lca.budaslounge.com"
