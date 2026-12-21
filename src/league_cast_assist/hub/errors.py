from __future__ import annotations

from typing import Any

# Codes for failures the hub did not report itself; every other code is contract §7.
UNREACHABLE = "hub_unreachable"
BAD_RESPONSE = "unexpected_response"
NOT_SIGNED_IN = "not_signed_in"
SIGN_IN_CANCELLED = "sign_in_cancelled"
SIGN_IN_FAILED = "sign_in_failed"
STORAGE_FAILED = "storage_failed"


class HubError(Exception):
    """Branch on ``code``; ``detail`` is for people. ``status`` is 0 for local failures."""

    def __init__(
        self, status: int, code: str, detail: str, extra: dict[str, Any] | None = None
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        # Fields after the three of contract §7, such as ``conflicts`` or ``claim``.
        self.extra = extra or {}

    @property
    def transient(self) -> bool:
        """Worth retrying: the hub was not reached, or failed on its side."""
        return self.code in (UNREACHABLE, BAD_RESPONSE) or self.status == 429 or self.status >= 500
