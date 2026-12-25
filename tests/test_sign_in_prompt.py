"""Producers are invited to sign in once; casters never see it."""

# The fixtures are imported from test_hub_client and named again as arguments.
# ruff: noqa: F811

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QLabel
from test_hub_client import (  # noqa: F401 (fixtures)
    BUDA,
    browser,
    client,
    clock,
    hub,
    make_client,
    ring,
    settle,
    window_parts,
)

from league_cast_assist.ui import main_window
from league_cast_assist.ui.hub_session import HubSession
from league_cast_assist.ui.main_window import MainWindow
from league_cast_assist.ui.sign_in_prompt import SignInPrompt


@pytest.fixture(autouse=True)
def league_question(monkeypatch):  # noqa: ANN001, ANN201
    """Answers the question about League's setting, and never touches the real file."""
    asked: list[bool] = []
    answer = [True]

    class Question:
        def __init__(self, *_args) -> None:  # noqa: ANN002
            pass

        def exec(self) -> int:
            asked.append(True)
            return int(answer[0])

    monkeypatch.setattr(main_window, "LeaguePlaybackDialog", Question)
    monkeypatch.setattr(main_window, "switch_playback_control_on", lambda: True)
    return asked, answer


@pytest.mark.parametrize("answer", [True, False])
def test_the_league_setting_is_asked_once(
    qapp, monkeypatch, window_parts, league_question, answer  # noqa: ANN001, F811
) -> None:
    asked, answers = league_question
    answers[0] = answer
    Offers(monkeypatch)
    monkeypatch.setattr(MainWindow, "_show_first_launch_if_needed", lambda _self: None)
    for _ in range(2):  # also somebody who has used LCA before gets it, once
        window = MainWindow(window_parts, show_onboarding=True)
        assert window._match_page.room_bar.may_change_league() is answer
        window.close()
        window.deleteLater()
        qapp.processEvents()
    assert asked == [True]
    assert window_parts.league_playback is answer


def test_the_question_and_its_tick_in_settings(qapp) -> None:  # noqa: ANN001
    from league_cast_assist.config import AppSettings
    from league_cast_assist.models import MatchState
    from league_cast_assist.ui.onboarding import LeaguePlaybackDialog
    from league_cast_assist.ui.settings_dialog import SettingsDialog

    question = LeaguePlaybackDialog()
    assert question.details.isHidden()
    question.more.click()
    assert not question.details.isHidden()
    assert r"Config\game.cfg" in question.details.text()
    question.accept()
    assert question.result() == 1
    dialog = SettingsDialog(AppSettings(), MatchState())
    dialog._accept_settings_without_closing()
    assert dialog.settings.league_playback is None  # still to be asked
    dialog._league_playback.setChecked(True)
    dialog._accept_settings_without_closing()
    assert dialog.settings.league_playback is True
    dialog._league_playback.setChecked(False)
    dialog._accept_settings_without_closing()
    assert dialog.settings.league_playback is False


class Offers:
    """Records each sign-in prompt instead of showing it."""

    def __init__(self, monkeypatch) -> None:  # noqa: ANN001
        self.count = 0
        test = self

        class Prompt:
            def __init__(self, *_args) -> None:  # noqa: ANN002
                test.count += 1

            def exec(self) -> int:
                return 0

        monkeypatch.setattr(main_window, "SignInPrompt", Prompt)


def first_run(monkeypatch, settings, role: str) -> MainWindow:  # noqa: ANN001
    class Roles:
        def __init__(self, *_args) -> None:  # noqa: ANN002
            pass

        def exec(self) -> int:
            return 1

        def role(self) -> str:
            return role

    monkeypatch.setattr(main_window, "RoleDialog", Roles)
    monkeypatch.setattr(MainWindow, "_show_first_launch_if_needed", lambda _self: None)
    settings.ui.role = None
    settings.league_playback = False  # asked before
    return MainWindow(settings, show_onboarding=True)


@pytest.mark.parametrize(("role", "offered"), [("caster", 0), ("producer", 1), ("both", 1)])
def test_first_run_offers_sign_in_to_producers_only(
    qapp, monkeypatch, window_parts, role, offered  # noqa: ANN001, F811
) -> None:
    offers = Offers(monkeypatch)
    window = first_run(monkeypatch, window_parts, role)
    try:
        assert offers.count == offered
        if role == "caster":
            assert window._tabs.currentWidget() is window._match_page
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_no_offer_when_the_role_was_already_set(qapp, monkeypatch, window_parts) -> None:  # noqa: ANN001, F811
    offers = Offers(monkeypatch)
    monkeypatch.setattr(MainWindow, "_show_first_launch_if_needed", lambda _self: None)
    window = MainWindow(window_parts, show_onboarding=True)
    try:
        assert offers.count == 0
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


@pytest.mark.parametrize(
    ("old", "new", "offered", "tab"),
    [
        ("caster", "producer", 1, None),
        ("caster", "both", 1, None),
        ("producer", "both", 0, None),
        ("producer", "caster", 0, "match"),
        ("both", "caster", 0, "match"),
    ],
)
def test_changing_role_in_settings(
    qapp, monkeypatch, window_parts, old, new, offered, tab  # noqa: ANN001, F811
) -> None:
    offers = Offers(monkeypatch)
    window_parts.ui.role = old
    window = MainWindow(window_parts, show_onboarding=False)
    try:
        window._tabs.setCurrentWidget(window._telestrator_page)

        class Settings:
            def __init__(self, settings, *_args) -> None:  # noqa: ANN001, ANN002
                self.settings = settings.model_copy(deep=True)
                self.settings.ui.role = new
                self.sync_requested = False

            def exec(self) -> int:
                return 1

        monkeypatch.setattr(main_window, "SettingsDialog", Settings)
        monkeypatch.setattr(MainWindow, "_restart_worker", lambda _self: None)
        window.open_settings()
        assert offers.count == offered
        expected = window._match_page if tab == "match" else window._telestrator_page
        assert window._tabs.currentWidget() is expected
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_signed_in_producers_are_not_asked(qapp, monkeypatch, window_parts, client) -> None:  # noqa: ANN001, F811
    offers = Offers(monkeypatch)
    window_parts.hub.user_id = BUDA  # remembered, with a token in Credential Manager
    window = first_run(monkeypatch, window_parts, "producer")
    try:
        assert offers.count == 0
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_signing_in_at_first_start_is_not_refreshed_again(
    qapp, monkeypatch, window_parts, hub  # noqa: ANN001
) -> None:
    monkeypatch.setattr("league_cast_assist.ui.hub_session.webbrowser.open", browser)

    class Prompt:
        def __init__(self, session, *_args) -> None:  # noqa: ANN001, ANN002
            self.session = session

        def exec(self) -> int:
            self.session.sign_in()
            settle(self.session)
            return 1

    monkeypatch.setattr(main_window, "SignInPrompt", Prompt)
    window = first_run(monkeypatch, window_parts, "producer")
    try:
        assert window._hub.client.user_name == "BigBuda"
        assert not window._hub.busy
        assert hub.paths().count("/auth/token") == 1  # no second refresh at start-up
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_prompt_signs_in_and_closes(qapp, hub, ring, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr("league_cast_assist.ui.hub_session.webbrowser.open", browser)
    session = HubSession(make_client(hub, ring))
    prompt = SignInPrompt(session)
    prompt.show()
    assert any("VoiceBots" in label.text() for label in prompt.findChildren(QLabel))
    prompt._sign_in.click()
    assert prompt._skip.text() == "Cancel"
    assert not prompt._sign_in.isEnabled()
    settle(session)
    assert session.client.signed_in
    assert prompt.result() == SignInPrompt.DialogCode.Accepted
    prompt.deleteLater()


def test_skipping_while_the_browser_is_open_gives_up(qapp, hub, ring, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr("league_cast_assist.ui.hub_session.webbrowser.open", lambda _url: True)
    session = HubSession(make_client(hub, ring))
    prompt = SignInPrompt(session)
    prompt.show()
    prompt._sign_in.click()
    prompt._skip.click()
    settle(session)
    assert prompt.result() == SignInPrompt.DialogCode.Rejected
    assert not session.client.signed_in
    assert session.error == ""
    prompt.deleteLater()


def test_a_failed_sign_in_stays_open_with_the_reason(qapp, hub, ring, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(
        "league_cast_assist.ui.hub_session.webbrowser.open",
        lambda url: browser(url, state="wrong"),
    )
    session = HubSession(make_client(hub, ring))
    prompt = SignInPrompt(session)
    prompt.show()
    prompt._sign_in.click()
    settle(session)
    assert prompt.isVisible()
    assert prompt._status.text() == "The sign-in reply was not valid. Try again."
    assert prompt._sign_in.isEnabled()
    prompt.reject()
    prompt.deleteLater()
