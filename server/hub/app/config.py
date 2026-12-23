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

    # -- Discord (contract §2). Secrets have no default; set them in the env file.
    discord_client_id: str = field(default_factory=lambda: _str("HUB_DISCORD_CLIENT_ID", ""))
    discord_client_secret: str = field(
        default_factory=lambda: _str("HUB_DISCORD_CLIENT_SECRET", ""), repr=False
    )
    discord_redirect_uri: str = field(
        default_factory=lambda: _str(
            "HUB_DISCORD_REDIRECT_URI", "https://lca.budaslounge.com/hub/auth/discord/callback"
        )
    )
    discord_bot_token: str = field(
        default_factory=lambda: _str("HUB_DISCORD_BOT_TOKEN", ""), repr=False
    )
    discord_guild_id: str = field(default_factory=lambda: _str("HUB_DISCORD_GUILD_ID", ""))
    # The test servers (contract §4.4); discord_guild_id is The Archives.
    test_guilds: tuple[str, ...] = field(default_factory=lambda: _list("HUB_TEST_GUILDS", ""))
    superadmins: tuple[str, ...] = field(default_factory=lambda: _list("HUB_SUPERADMINS", ""))

    # -- The orchestrator's node list (contract §5.3). Without a token it is not read.
    orchestrator_url: str = field(
        default_factory=lambda: _str("HUB_ORCHESTRATOR_URL", "http://192.168.1.20:8080").rstrip("/")
    )
    orchestrator_read_token: str = field(
        default_factory=lambda: _str("HUB_ORCHESTRATOR_READ_TOKEN", ""), repr=False
    )

    # -- Switching the machines on and off (contract §11.6): off, watch or on.
    power_mode: str = field(default_factory=lambda: _str("HUB_POWER_MODE", "off").lower())
    orchestrator_power_token: str = field(
        default_factory=lambda: _str("HUB_ORCHESTRATOR_POWER_TOKEN", ""), repr=False
    )
    orchestrator_mac: str = field(default_factory=lambda: _str("HUB_ORCHESTRATOR_MAC", ""))

    @property
    def test_servers(self) -> tuple[str, ...]:
        """``test_guilds`` without repeats. The Archives is never a test server."""
        return tuple(g for g in dict.fromkeys(self.test_guilds) if g != self.discord_guild_id)

    @property
    def discord_configured(self) -> bool:
        return all(
            (
                self.discord_client_id,
                self.discord_client_secret,
                self.discord_redirect_uri,
                self.discord_bot_token,
                self.discord_guild_id,
            )
        )
