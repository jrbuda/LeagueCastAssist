"""The refresh token in Windows Credential Manager, and nowhere else (contract §3.4)."""

from __future__ import annotations

from typing import Protocol

from keyring.errors import KeyringError, PasswordDeleteError

from league_cast_assist.hub.errors import STORAGE_FAILED, HubError

SERVICE = "LeagueCastAssist Hub"


class Backend(Protocol):
    def get_password(self, service: str, username: str) -> str | None: ...
    def set_password(self, service: str, username: str, password: str) -> None: ...
    def delete_password(self, service: str, username: str) -> None: ...


def _windows_backend() -> Backend:
    # Named outright: keyring's own choice can be changed by a config file or an
    # environment variable, and the token must not end up in another store.
    from keyring.backends.Windows import WinVaultKeyring

    return WinVaultKeyring()


class TokenStore:
    def __init__(self, backend: Backend | None = None) -> None:
        self._backend = backend or _windows_backend()

    def load(self, user_id: str) -> str | None:
        try:
            return self._backend.get_password(SERVICE, user_id)
        except (KeyringError, OSError) as exc:
            raise _failed("read") from exc

    def save(self, user_id: str, refresh_token: str) -> None:
        try:
            self._backend.set_password(SERVICE, user_id, refresh_token)
        except (KeyringError, OSError) as exc:
            raise _failed("save") from exc

    def delete(self, user_id: str) -> None:
        try:
            self._backend.delete_password(SERVICE, user_id)
        except PasswordDeleteError:
            pass  # it was not there
        except (KeyringError, OSError) as exc:
            raise _failed("delete") from exc


def _failed(verb: str) -> HubError:
    return HubError(
        0, STORAGE_FAILED, f"Windows Credential Manager could not {verb} the hub sign-in."
    )
