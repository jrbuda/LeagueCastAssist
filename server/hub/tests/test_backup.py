"""The daily copy of the database."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import manage
from app.backup import BackupError, back_up
from app.config import Settings
from app.db import Database

DAY = 24 * 3600
NOW = 1_800_000_000.0


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "hub.db"))
    database.open()
    yield database
    database.close()


def _add(db: Database, value: str) -> None:
    db.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('note', ?)", (value,))


def _note(path: Path) -> str:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT value FROM meta WHERE key='note'").fetchone()[0]


def test_copy_of_a_running_hub_has_the_latest_change(db, tmp_path):
    _add(db, "just now")  # still in the -wal file: the hub has the database open
    copy = back_up(db.path, str(tmp_path / "b"), 14, NOW)
    assert _note(copy) == "just now"
    assert [p.name for p in copy.parent.iterdir()] == [copy.name]


def test_only_the_newest_are_kept_and_nothing_else_is_touched(db, tmp_path):
    folder = tmp_path / "b"
    folder.mkdir()
    (folder / "mine.db").write_text("x")
    copies = [back_up(db.path, str(folder), 3, NOW + day * DAY) for day in range(5)]
    assert sorted(folder.iterdir()) == sorted([*copies[-3:], folder / "mine.db"])


def test_second_run_of_a_day_replaces_the_first(db, tmp_path):
    _add(db, "one")
    first = back_up(db.path, str(tmp_path / "b"), 14, NOW)
    _add(db, "two")
    assert back_up(db.path, str(tmp_path / "b"), 14, NOW) == first
    assert _note(first) == "two"


def test_failure_keeps_the_older_copies(db, tmp_path):
    copy = back_up(db.path, str(tmp_path / "b"), 1, NOW)
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database" * 100)
    with pytest.raises(sqlite3.Error):
        back_up(str(broken), str(copy.parent), 1, NOW + DAY)
    with pytest.raises(BackupError):
        back_up(str(tmp_path / "missing.db"), str(copy.parent), 1, NOW + DAY)
    assert list(copy.parent.iterdir()) == [copy]
    assert not (tmp_path / "missing.db").exists()


def test_command(db, tmp_path, capsys):
    settings = Settings(db_path=db.path)
    assert manage.main(["backup"], settings=settings, clock=lambda: NOW) == 0
    assert str(tmp_path / "backups") in capsys.readouterr().out
    gone = Settings(db_path=str(tmp_path / "no.db"))
    assert manage.main(["backup"], settings=gone, clock=lambda: NOW) == 1
    assert "no database" in capsys.readouterr().err
