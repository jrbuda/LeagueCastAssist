"""Append-only audit log (contract §10).

One JSON line per action in ``HUB_AUDIT_DIR/audit-YYYY-MM-DD.jsonl`` (UTC date),
kept for 90 days. A field whose name contains ``token``, ``secret`` or
``password`` is refused, so a token can never be written by mistake.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Callable
from datetime import date, datetime, timezone
from typing import Any

RETENTION_DAYS = 90
FORBIDDEN_PARTS = ("token", "secret", "password")
FILE_RE = re.compile(r"^audit-(\d{4})-(\d{2})-(\d{2})\.jsonl$")


class AuditLog:
    def __init__(self, directory: str, *, clock: Callable[[], float] = time.time) -> None:
        self.directory = directory
        self.clock = clock
        self._lock = threading.Lock()

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc)

    def write(self, **fields: Any) -> dict[str, Any]:
        for name in fields:
            lowered = name.lower()
            if any(part in lowered for part in FORBIDDEN_PARTS):
                raise ValueError(f"audit field {name!r} looks like a secret and is refused")
        now = self._now()
        record: dict[str, Any] = {"ts": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
        record.update(fields)
        line = json.dumps(record, ensure_ascii=False, separators=(", ", ": ")) + "\n"
        path = os.path.join(self.directory, f"audit-{now.strftime('%Y-%m-%d')}.jsonl")
        with self._lock:
            os.makedirs(self.directory, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line)
        return record

    def prune(self) -> list[str]:
        """Delete files more than ``RETENTION_DAYS`` old. Returns the names deleted."""
        today = self._now().date()
        deleted: list[str] = []
        try:
            names = os.listdir(self.directory)
        except FileNotFoundError:
            return deleted
        for name in sorted(names):
            match = FILE_RE.match(name)
            if not match:
                continue
            try:
                day = date(int(match[1]), int(match[2]), int(match[3]))
            except ValueError:
                continue
            if (today - day).days > RETENTION_DAYS:
                os.remove(os.path.join(self.directory, name))
                deleted.append(name)
        return deleted


_default: AuditLog | None = None


def configure(log: AuditLog) -> None:
    """Set the log that the module-level ``write`` uses (done at app start-up)."""
    global _default
    _default = log


def write(**fields: Any) -> dict[str, Any]:
    if _default is None:
        raise RuntimeError("audit log is not configured")
    return _default.write(**fields)
