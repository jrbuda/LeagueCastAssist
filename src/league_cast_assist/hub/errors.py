from __future__ import annotations

# Codes for failures the hub did not report itself; every other code is contract §7.
UNREACHABLE = "hub_unreachable"
BAD_RESPONSE = "unexpected_response"
NOT_SIGNED_IN = "not_signed_in"
SIGN_IN_CANCELLED = "sign_in_cancelled"
SIGN_IN_FAILED = "sign_in_failed"
STORAGE_FAILED = "storage_failed"


class HubError(Exception):
    """Branch on ``code``; ``detail`` is for people. ``status`` is 0 for local failures."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
