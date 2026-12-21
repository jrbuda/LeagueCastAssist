"""LCA's hub client against a fake hub, with a real loopback listener."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from email.utils import formatdate
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from keyring.errors import KeyringError, PasswordDeleteError
from PySide6.QtCore import QEventLoop, QTimer

from league_cast_assist import config
from league_cast_assist.config import AppSettings
from league_cast_assist.hub.client import HubClient
from league_cast_assist.hub.errors import HubError
from league_cast_assist.hub.loopback import LoopbackListener
from league_cast_assist.hub.token_store import SERVICE, TokenStore
from league_cast_assist.models import MatchState
from league_cast_assist.ui.hub_session import HubSession
from league_cast_assist.ui.main_window import MainWindow
from league_cast_assist.ui.settings_dialog import SettingsDialog

BASE = "https://hub.test/hub"
BUDA = "100000000000000001"
HOME = {"id": "900000000000000001", "name": "The Archives"}
LOUNGE = {"id": "900000000000000002", "name": "Buda's Lounge"}


class FakeKeyring:
    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}
        self.broken = False

    def get_password(self, service: str, username: str) -> str | None:
        return self.entries.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        if self.broken:
            raise KeyringError("no")
        self.entries[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.entries:
            raise PasswordDeleteError("gone")
        del self.entries[(service, username)]


class FakeHub:
    """Tokens are ``access-secret-N`` / ``rt_secret-N``; only the last refresh token works."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.servers = [HOME]
        self.issued = 0
        self.refresh_error: tuple[int, str] | None = None
        self.offline = False
        self.clock_ahead = 0

    @property
    def refresh_token(self) -> str:
        return f"rt_secret-{self.issued}"

    def paths(self) -> list[str]:
        return [path for path, _ in self.calls]

    def pair(self, server: str) -> httpx.Response:
        self.issued += 1
        now = int(time.time()) + self.clock_ahead
        return httpx.Response(
            200,
            headers={"Date": formatdate(now, usegmt=True)},
            json={
                "access_token": f"access-secret-{self.issued}",
                "access_expires_at": now + 600,
                "refresh_token": self.refresh_token,
                "refresh_expires_at": now + 14 * 86400,
                "user": {
                    "id": BUDA,
                    "name": "BigBuda",
                    "server": server,
                    "tier": "producer",
                    "scopes": ["hub:claim"],
                    "servers": self.servers,
                    "superadmin": False,
                },
            },
        )

    def error(self, status: int, code: str) -> httpx.Response:
        return httpx.Response(status, json={"ok": False, "error": code, "detail": f"No: {code}."})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.offline:
            raise httpx.ConnectError("down")
        body = json.loads(request.content or b"{}")
        path = request.url.path.removeprefix("/hub")
        self.calls.append((path, body))
        if path == "/auth/token":
            return self.pair(self.servers[0]["id"])
        if path == "/auth/refresh":
            if self.refresh_error is not None:
                return self.error(*self.refresh_error)
            if body["refresh_token"] != self.refresh_token:
                return self.error(401, "token_invalid")
            server = body.get("server", self.servers[0]["id"])
            if server not in [s["id"] for s in self.servers]:
                return self.error(403, "not_permitted")
            return self.pair(server)
        if path == "/auth/revoke":
            return httpx.Response(200, json={"ok": True})
        if path == "/me":
            return httpx.Response(200, json={"bearer": request.headers["authorization"]})
        return httpx.Response(502, text="<html>bad gateway</html>")


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def hub() -> FakeHub:
    return FakeHub()


@pytest.fixture
def ring() -> FakeKeyring:
    return FakeKeyring()


@pytest.fixture
def clock() -> Clock:
    return Clock()


def make_client(hub: FakeHub, ring: FakeKeyring, clock=time.monotonic, **kwargs) -> HubClient:  # noqa: ANN001, ANN003
    http = httpx.Client(transport=httpx.MockTransport(hub))
    return HubClient(BASE, TokenStore(ring), http, clock=clock, **kwargs)


def browser(url: str, state: str | None = None) -> None:
    """Stands in for the browser and Discord: goes straight back to LCA."""
    query = parse_qs(urlsplit(url).query)
    port = query["redirect_port"][0]
    params = {"code": "code-secret", "state": state or query["state"][0]}
    httpx.get(f"http://127.0.0.1:{port}/callback", params=params, trust_env=False)


@pytest.fixture
def client(hub, ring, clock) -> HubClient:  # noqa: ANN001
    client = make_client(hub, ring, clock)
    client.sign_in(browser)
    return client


# ── sign-in ────────────────────────────────────────────────────────────────


def test_sign_in_round_trip(hub, ring) -> None:  # noqa: ANN001
    client = make_client(hub, ring)
    opened = []

    def open_url(url: str) -> None:
        opened.append(url)
        browser(url)

    user = client.sign_in(open_url)
    assert (user.id, user.name, user.server) == (BUDA, "BigBuda", HOME["id"])
    assert client.signed_in
    assert opened[0].startswith(f"{BASE}/auth/start?")
    ((path, body),) = hub.calls
    assert path == "/auth/token"
    assert body["code"] == "code-secret"
    assert body["code_verifier"] not in opened[0]
    assert ring.entries == {(SERVICE, BUDA): "rt_secret-1"}
    assert client.me() == {"bearer": "Bearer access-secret-1"}


def test_wrong_state_is_rejected(hub, ring) -> None:  # noqa: ANN001
    client = make_client(hub, ring)
    with pytest.raises(HubError) as caught:
        client.sign_in(lambda url: browser(url, state="someone-elses"))
    assert caught.value.code == "sign_in_failed"
    assert hub.calls == []
    assert not client.signed_in


def test_sign_in_can_be_cancelled(hub, ring) -> None:  # noqa: ANN001
    cancelled = threading.Event()
    with pytest.raises(HubError) as caught:
        make_client(hub, ring).sign_in(lambda _url: cancelled.set(), cancelled)
    assert caught.value.code == "sign_in_cancelled"


def test_listener_is_loopback_only_and_answers_one_callback() -> None:
    with LoopbackListener("st") as listener:
        host, port = listener.address
        assert host == "127.0.0.1"
        # A browser's spare connection that never sends anything must not block it.
        with socket.create_connection((host, port)):
            url = f"http://127.0.0.1:{port}"
            assert httpx.get(f"{url}/favicon.ico", trust_env=False).status_code == 404
            page = httpx.get(f"{url}/callback?code=c&state=st", trust_env=False)
            assert "Signed in. You can close this tab." in page.text
            assert httpx.get(f"{url}/callback?code=x&state=st", trust_env=False).status_code == 404
            assert listener.wait(threading.Event(), timeout=5) == ("c", "st")
    with pytest.raises(httpx.ConnectError):
        httpx.get(f"{url}/callback", trust_env=False)


def test_listener_times_out() -> None:
    with LoopbackListener("st") as listener, pytest.raises(HubError) as caught:
        listener.wait(threading.Event(), timeout=0.2)
    assert caught.value.code == "sign_in_failed"


# ── refreshing ─────────────────────────────────────────────────────────────


def test_refreshes_only_below_two_minutes_and_stores_the_new_token(
    hub, ring, clock, client  # noqa: ANN001
) -> None:
    clock.now += 479
    assert client.access_token() == "access-secret-1"
    clock.now += 2
    assert client.access_token() == "access-secret-2"
    assert ring.entries == {(SERVICE, BUDA): "rt_secret-2"}
    assert hub.paths() == ["/auth/token", "/auth/refresh"]


def test_a_wrong_pc_clock_does_not_matter(hub, ring, clock) -> None:  # noqa: ANN001
    hub.clock_ahead = -3600
    client = make_client(hub, ring, clock)
    client.sign_in(browser)
    assert client.access_token() == "access-secret-1"


def test_many_threads_refresh_once(hub, clock, client) -> None:  # noqa: ANN001
    clock.now += 599
    start = threading.Barrier(8)
    tokens = []

    def ask() -> None:
        start.wait()
        tokens.append(client.access_token())

    threads = [threading.Thread(target=ask) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert tokens == ["access-secret-2"] * 8
    assert hub.paths().count("/auth/refresh") == 1


@pytest.mark.parametrize("error", [(403, "gate_refused"), (401, "token_invalid")])
def test_refused_refresh_signs_out(hub, ring, clock, client, error) -> None:  # noqa: ANN001
    hub.refresh_error = error
    clock.now += 500
    with pytest.raises(HubError) as caught:
        client.resume()
    assert (caught.value.status, caught.value.code) == error
    assert not client.signed_in
    assert ring.entries == {}


def test_an_outage_keeps_the_sign_in(hub, ring, clock, client) -> None:  # noqa: ANN001
    hub.offline = True
    clock.now += 500
    assert client.access_token() == "access-secret-1"  # 100 s left: still good
    clock.now += 101
    with pytest.raises(HubError) as caught:
        client.access_token()
    assert caught.value.code == "hub_unreachable"
    assert client.signed_in
    hub.offline = False
    assert client.access_token() == "access-secret-2"


def test_a_token_that_cannot_be_stored_ends_the_sign_in(
    hub, ring, clock, client  # noqa: ANN001
) -> None:
    ring.broken = True
    clock.now += 500
    with pytest.raises(HubError) as caught:
        client.resume()
    assert caught.value.code == "storage_failed"
    assert not client.signed_in
    assert hub.calls[-1] == ("/auth/revoke", {"refresh_token": "rt_secret-2"})


def test_resume_after_restart(hub, ring, client) -> None:  # noqa: ANN001
    again = make_client(hub, ring, user_id=BUDA, user_name="BigBuda")
    again.resume()
    assert again.user is not None
    assert ring.entries == {(SERVICE, BUDA): "rt_secret-2"}


def test_resume_without_a_stored_token_forgets_the_user(hub, ring) -> None:  # noqa: ANN001
    client = make_client(hub, ring, user_id=BUDA, user_name="BigBuda")
    client.resume()
    assert not client.signed_in
    assert hub.calls == []


@pytest.mark.parametrize("offline", [False, True])
def test_sign_out(hub, ring, client, offline) -> None:  # noqa: ANN001
    hub.offline = offline
    client.sign_out()
    assert not client.signed_in
    assert ring.entries == {}
    if not offline:
        assert hub.calls[-1] == ("/auth/revoke", {"refresh_token": "rt_secret-1"})
    with pytest.raises(HubError) as caught:
        client.access_token()
    assert caught.value.code == "not_signed_in"


def test_errors_without_a_contract_body(client) -> None:  # noqa: ANN001
    with pytest.raises(HubError) as caught:
        client.request("GET", "/broken")
    assert (caught.value.status, caught.value.code) == (502, "unexpected_response")


# ── servers ────────────────────────────────────────────────────────────────


def test_switching_servers_sticks(hub, clock, client) -> None:  # noqa: ANN001
    hub.servers = [HOME, LOUNGE]
    assert client.switch_server(LOUNGE["id"]).server == LOUNGE["id"]
    clock.now += 500
    client.access_token()
    assert client.user.server == LOUNGE["id"]
    assert hub.calls[-1][1]["server"] == LOUNGE["id"]


def test_a_lost_server_falls_back_without_signing_out(hub, ring, client) -> None:  # noqa: ANN001
    again = make_client(hub, ring, user_id=BUDA, server=LOUNGE["id"])
    again.resume()
    assert again.user.server == HOME["id"]
    assert again.server is None
    with pytest.raises(HubError) as caught:
        again.switch_server(LOUNGE["id"])
    assert caught.value.code == "not_permitted"
    assert again.signed_in
    assert again.user.server == HOME["id"]


def test_a_failed_switch_keeps_the_old_choice(hub, client) -> None:  # noqa: ANN001
    hub.offline = True
    with pytest.raises(HubError):
        client.switch_server(LOUNGE["id"])
    assert client.server is None


# ── no token leaks ─────────────────────────────────────────────────────────


def test_no_token_reaches_the_log(hub, ring, clock, caplog, capfd) -> None:  # noqa: ANN001
    caplog.set_level(logging.DEBUG)
    for name in ("httpx", "httpcore", "keyring", "asyncio"):
        logging.getLogger(name).setLevel(logging.DEBUG)
    client = make_client(hub, ring, clock)
    client.sign_in(browser)
    clock.now += 500
    client.me()
    hub.offline = True
    clock.now += 700
    with pytest.raises(HubError):
        client.me()
    hub.offline = False
    hub.refresh_error = (403, "gate_refused")
    with pytest.raises(HubError):
        client.me()
    # The fake browser logs its own request to the listener; that is not LCA's log.
    ours = [r for r in caplog.records if "/callback" not in r.getMessage()]
    text = "\n".join(f"{r.getMessage()} {r.args} {r.exc_info}" for r in ours)
    text += "".join(capfd.readouterr())
    assert "auth/refresh" in text  # the log did record the calls
    assert "secret" not in text


# ── UI ─────────────────────────────────────────────────────────────────────


def settle(session: HubSession) -> None:
    """Runs the event loop until the session's operation is over."""
    loop = QEventLoop()
    session.changed.connect(lambda: None if session.busy else loop.quit())
    QTimer.singleShot(5000, loop.quit)
    if session.busy:
        loop.exec()
    assert not session.busy


def dialog_for(session: HubSession, role: str = "producer") -> SettingsDialog:
    settings = AppSettings()
    settings.ui.role = role
    return SettingsDialog(settings, MatchState(), hub=session)


@pytest.mark.parametrize(("role", "visible"), [("caster", 0), ("producer", 1), ("both", 1)])
def test_hub_tab_follows_the_role(qapp, hub, ring, role, visible) -> None:  # noqa: ANN001
    dialog = dialog_for(HubSession(make_client(hub, ring)), role)
    index = dialog._tabs.indexOf(dialog._hub_tab)
    assert dialog._tabs.isTabVisible(index) is bool(visible)
    dialog._role_buttons._buttons["both"].setChecked(True)
    assert dialog._tabs.isTabVisible(index)
    dialog._role_buttons._buttons["caster"].setChecked(True)
    assert not dialog._tabs.isTabVisible(index)
    dialog.deleteLater()


def test_dialog_signs_in_and_out(qapp, hub, ring, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr("league_cast_assist.ui.hub_session.webbrowser.open", browser)
    session = HubSession(make_client(hub, ring))
    dialog = dialog_for(session)
    assert dialog._hub_status.text() == "Not signed in"
    dialog._hub_button.click()
    assert dialog._hub_button.text() == "Cancel"
    settle(session)
    assert dialog._hub_status.text() == "Signed in as BigBuda"
    assert dialog._hub_server_row.isHidden()
    assert "Archives" not in dialog._hub_error.text()
    dialog._hub_button.click()
    settle(session)
    assert dialog._hub_status.text() == "Not signed in"
    dialog.deleteLater()


def test_closing_the_dialog_cancels_the_sign_in(qapp, hub, ring, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr("league_cast_assist.ui.hub_session.webbrowser.open", lambda _url: True)
    session = HubSession(make_client(hub, ring))
    dialog = dialog_for(session)
    dialog._hub_button.click()
    dialog.reject()
    settle(session)
    assert session.error == ""
    assert not session.client.signed_in
    dialog.deleteLater()


def test_server_choice_only_with_more_than_one(qapp, hub, client) -> None:  # noqa: ANN001
    hub.servers = [HOME, LOUNGE]
    client.resume()
    session = HubSession(client)
    dialog = dialog_for(session)
    assert not dialog._hub_server_row.isHidden()
    names = [dialog._hub_server.itemText(i) for i in range(dialog._hub_server.count())]
    assert names == ["The Archives", "Buda's Lounge"]
    dialog._hub_server.setCurrentIndex(1)
    dialog._hub_server.activated.emit(1)
    settle(session)
    assert client.user.server == LOUNGE["id"]
    assert dialog._hub_server.currentData() == LOUNGE["id"]
    # Tester access removed: back to one server, with the hub's reason.
    hub.servers = [HOME]
    session.switch_server(LOUNGE["id"])
    settle(session)
    assert dialog._hub_server_row.isHidden()
    assert dialog._hub_error.text() == "No: not_permitted."
    dialog.deleteLater()


@pytest.fixture
def window_parts(hub, ring, tmp_path, monkeypatch) -> AppSettings:  # noqa: ANN001
    """Settings for a MainWindow that talks to the fake hub and keyring only."""
    http = httpx.Client(transport=httpx.MockTransport(hub))
    monkeypatch.setattr(config, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(MainWindow, "_start_worker", lambda _self: None)
    monkeypatch.setattr("league_cast_assist.ui.main_window.TokenStore", lambda: TokenStore(ring))
    monkeypatch.setattr("league_cast_assist.ui.main_window.httpx.Client", lambda **_kw: http)
    settings = AppSettings()
    settings.ui.role = "producer"
    settings.catalog.sync_on_launch = False
    settings.music.overlay_enabled = False
    return settings


@pytest.mark.parametrize("role", ["producer", "caster"])
def test_main_window_resumes_and_remembers(
    qapp, hub, client, tmp_path, window_parts, role  # noqa: ANN001
) -> None:
    window_parts.ui.role = role
    window_parts.hub.user_id = BUDA
    window_parts.hub.server = LOUNGE["id"]
    window = MainWindow(window_parts, show_onboarding=False)
    try:
        assert window._hub.busy is (role == "producer")
        settle(window._hub)
        if role == "producer":
            saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
            assert saved["hub"]["user_name"] == "BigBuda"
            assert saved["hub"]["server"] is None  # no longer available
            assert "secret" not in json.dumps(saved["hub"])
        else:
            assert hub.paths().count("/auth/refresh") == 0
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_closing_the_app_does_not_wait_for_the_browser(
    qapp, window_parts, monkeypatch  # noqa: ANN001
) -> None:
    monkeypatch.setattr("league_cast_assist.ui.hub_session.webbrowser.open", lambda _url: True)
    window = MainWindow(window_parts, show_onboarding=False)
    window.show()
    window._hub.sign_in()
    window.close()
    settle(window._hub)
    qapp.processEvents()
    assert not window.isVisible()
    window.deleteLater()
    qapp.processEvents()
