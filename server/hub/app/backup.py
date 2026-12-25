"""A daily copy of the hub's database, made while the hub runs."""

from __future__ import annotations

import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

NAME = re.compile(r"hub-\d{8}\.db")


class BackupError(Exception):
    """There is no new copy; the older ones are untouched."""


def back_up(db_path: str, folder: str, keep: int, now: float) -> Path:
    """Copy, check the copy, and only then let go of all but the newest ``keep``.

    One copy a day: a second run on the same day replaces the first.
    """
    if not os.path.isfile(db_path):
        raise BackupError(f"there is no database at {db_path}")
    target = Path(folder)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    copy = target / time.strftime("hub-%Y%m%d.db", time.localtime(now))
    part = copy.with_suffix(".part")
    part.unlink(missing_ok=True)
    os.close(os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        # SQLite's own copy also has what still waits in the -wal file; cp would miss it.
        with closing(sqlite3.connect(db_path)) as live, closing(sqlite3.connect(part)) as saved:
            live.backup(saved)
            saved.execute("PRAGMA journal_mode=DELETE")  # one file, nothing beside it
            found = saved.execute("PRAGMA integrity_check").fetchone()[0]
            if found != "ok":
                raise BackupError(f"the copy is damaged: {found}")
            if not saved.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone():
                raise BackupError(f"{db_path} is not the hub's database")
        os.replace(part, copy)
    finally:
        part.unlink(missing_ok=True)
    copies = sorted(p for p in target.iterdir() if NAME.fullmatch(p.name))
    for old in copies[:-keep]:
        old.unlink()
    return copy
