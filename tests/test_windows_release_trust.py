from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

from league_cast_assist import __version__ as APP_VERSION


def _load_version_writer() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "write_version_info.py"
    spec = importlib.util.spec_from_file_location("write_version_info", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_version_resources_use_the_app_version() -> None:
    writer = _load_version_writer()
    version = writer.read_version()

    assert version == APP_VERSION
    parts = [int(part) for part in version.split(".")]
    expected_parts = ", ".join(str(part) for part in parts + [0] * (4 - len(parts)))
    assert writer.version_comma(version) == expected_parts

    main_resource = writer.render(version, writer.TARGETS[0])
    updater_resource = writer.render(version, writer.TARGETS[1])
    assert "StringStruct('ProductName', 'LeagueCastAssist')" in main_resource
    assert f"StringStruct('ProductVersion', '{version}')" in main_resource
    assert "StringStruct('OriginalFilename', 'LeagueCastAssist.exe')" in main_resource
    assert "StringStruct('OriginalFilename', 'updater.exe')" in updater_resource


def test_install_update_does_not_hide_the_updater_process(monkeypatch, tmp_path) -> None:
    from league_cast_assist import update as update_module

    source = tmp_path / "LeagueCastAssist-v9.9.9.exe"
    target = tmp_path / "LeagueCastAssist.exe"
    updater = tmp_path / "updater.exe"
    for path in (source, target, updater):
        path.write_bytes(b"MZ")

    calls: list[tuple[list[str], dict[str, object]]] = []

    class FakePopen:
        def __init__(self, args: list[str], **kwargs: object) -> None:
            calls.append((args, kwargs))

    monkeypatch.setattr(update_module, "can_install_downloaded_update", lambda: True)
    monkeypatch.setattr(update_module, "_updater_exe_path", lambda: updater)
    monkeypatch.setattr(update_module.sys, "executable", str(target))
    monkeypatch.setattr(update_module.subprocess, "Popen", FakePopen)

    update_module.install_update_after_exit(source)

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == str(updater)
    assert "--source" in args
    assert "creationflags" not in kwargs


def test_updater_relaunch_does_not_hide_the_app_process(monkeypatch, tmp_path) -> None:
    from leaguecastassist_updater import updater as updater_module

    source = tmp_path / "LeagueCastAssist-v9.9.9.exe"
    target = tmp_path / "LeagueCastAssist.exe"
    source.write_bytes(b"new")
    target.write_bytes(b"old")

    calls: list[tuple[list[str], dict[str, object]]] = []

    class FakePopen:
        def __init__(self, args: list[str], **kwargs: object) -> None:
            calls.append((args, kwargs))

    monkeypatch.setattr(updater_module, "_wait_for_pid", lambda pid: True)
    monkeypatch.setattr(updater_module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(updater_module.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(updater_module, "_log", lambda message: None)

    updater_module._install(source=source, target=target, pid=1234)

    assert target.read_bytes() == b"new"
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == str(target)
    assert "creationflags" not in kwargs
