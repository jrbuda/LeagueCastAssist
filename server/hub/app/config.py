"""Hub settings, read from the environment (``/etc/lca-hub.env`` in production).

Every variable is listed in ``deploy/hub.env.example``. No secret has a default.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip()


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


def _list(name: str, default: str) -> tuple[str, ...]:
    raw = _str(name, default)
    return tuple(part.strip() for part in raw.split(",") if part.strip())


@dataclass(frozen=True)
class Settings:
    db_path: str = field(default_factory=lambda: _str("HUB_DB_PATH", "/var/lib/lca-hub/hub.db"))
    key_dir: str = field(default_factory=lambda: _str("HUB_KEY_DIR", "/var/lib/lca-hub/keys"))
    audit_dir: str = field(default_factory=lambda: _str("HUB_AUDIT_DIR", "/var/log/lca-hub/audit"))
    log_dir: str = field(default_factory=lambda: _str("HUB_LOG_DIR", "/var/log/lca-hub"))
    channels: tuple[str, ...] = field(
        default_factory=lambda: _list(
            "HUB_CHANNELS", "thearchiveslol,thearchiveslol2,thearchiveslol3"
        )
    )
    issuer: str = field(
        default_factory=lambda: _str("HUB_ISSUER", "https://lca.budaslounge.com/hub").rstrip("/")
    )
    host: str = field(default_factory=lambda: _str("HUB_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _int("HUB_PORT", 38060))
