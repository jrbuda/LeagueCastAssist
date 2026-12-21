"""Read one guild's grants from the VoiceBots panel's ``permissions.json`` (contract §11.1)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

TIER_MAP = {"viewer": "viewer", "user": "producer", "admin": "admin"}
DISCORD_ID_RE = re.compile(r"[0-9]{15,21}")


class GrantsError(Exception):
    """The file cannot be imported; the message says why."""


@dataclass
class Grants:
    rows: list[tuple[str, str, str]] = field(default_factory=list)  # (kind, id, hub tier)
    warnings: list[str] = field(default_factory=list)


def read_grants(path: str, guild_id: str) -> Grants:
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise GrantsError(f"cannot read {path}: {exc}") from None
    guilds = data.get("guilds") if isinstance(data, dict) else None
    bucket = guilds.get(guild_id) if isinstance(guilds, dict) else None
    if not isinstance(bucket, dict):
        raise GrantsError(
            f"{path} has no grants of its own for guild {guild_id}; "
            "the panel's default grants are not imported"
        )
    grants = Grants()
    for kind, key in (("role", "roles"), ("user", "users")):
        entries = bucket.get(key)
        for entry_id, entry in (entries if isinstance(entries, dict) else {}).items():
            _read_entry(grants, kind, entry_id, entry)
    if bucket.get("denyOthers") is False:
        grants.warnings.append(
            "the panel lets everyone else in as "
            f"{bucket.get('defaultTier', 'viewer')}; in the hub they get none"
        )
    return grants


def _read_entry(grants: Grants, kind: str, entry_id: str, entry: Any) -> None:
    name = f"{kind} {entry_id}"
    tier = entry.get("tier") if isinstance(entry, dict) else None
    if not DISCORD_ID_RE.fullmatch(entry_id):
        grants.warnings.append(f"{name}: skipped, not a Discord id")
        return
    if not isinstance(tier, str) or tier not in TIER_MAP:
        grants.warnings.append(f"{name}: skipped, no usable tier")
        return
    grants.rows.append((kind, entry_id, TIER_MAP[tier]))
    actions = entry.get("actions")
    if isinstance(actions, dict) and actions:
        listed = ", ".join(f"{a}={'on' if v else 'off'}" for a, v in actions.items())
        grants.warnings.append(
            f"{name}: per-action settings are not imported ({listed}); "
            f"the full {TIER_MAP[tier]} tier applies"
        )
