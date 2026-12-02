from __future__ import annotations

from pathlib import Path

from league_cast_assist.data.client_discovery import ClientDiscovery


def _write_lockfile(path: Path) -> None:
    path.write_text("LeagueClient:1234:54321:secret:https", encoding="utf-8")


def test_lockfile_is_resolved_once(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    lockfile = tmp_path / "lockfile"
    _write_lockfile(lockfile)

    discovery = ClientDiscovery()
    monkeypatch.setattr(discovery, "DEFAULT_LOCKFILE_LOCATIONS", (lockfile,))

    calls = []
    monkeypatch.setattr(
        discovery,
        "_process_lockfile_candidates",
        lambda: calls.append(1) or [],
    )

    assert discovery.find_lockfile() == lockfile
    assert discovery.find_lockfile() == lockfile
    assert discovery.find_lockfile() == lockfile
    # One scan at most -- the expensive process walk must not run per poll.
    assert calls == []


def test_lockfile_cache_is_dropped_when_the_file_disappears(tmp_path: Path, monkeypatch) -> None:
    lockfile = tmp_path / "lockfile"
    _write_lockfile(lockfile)

    discovery = ClientDiscovery()
    monkeypatch.setattr(discovery, "DEFAULT_LOCKFILE_LOCATIONS", (lockfile,))
    assert discovery.find_lockfile() == lockfile

    lockfile.unlink()
    scans = []
    monkeypatch.setattr(
        discovery,
        "_process_lockfile_candidates",
        lambda: scans.append(1) or [],
    )

    assert discovery.find_lockfile() is None
    assert scans == [1]


def test_connection_is_parsed_from_the_lockfile(tmp_path: Path, monkeypatch) -> None:
    lockfile = tmp_path / "lockfile"
    _write_lockfile(lockfile)

    discovery = ClientDiscovery()
    monkeypatch.setattr(discovery, "DEFAULT_LOCKFILE_LOCATIONS", (lockfile,))

    connection = discovery.read_lcu_connection()
    assert connection is not None
    assert connection.port == 54321
    assert connection.protocol == "https"
