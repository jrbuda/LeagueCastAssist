from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

T0 = 1_797_000_000.0  # 2026-12-11 UTC


class FakeClock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "hub.db"),
        key_dir=str(tmp_path / "keys"),
        audit_dir=str(tmp_path / "audit"),
        log_dir=str(tmp_path / "logs"),
        channels=("thearchiveslol", "thearchiveslol2", "thearchiveslol3"),
        issuer="https://lca.budaslounge.com/hub",
    )


@pytest.fixture
def client(settings, clock):
    app = create_app(settings, clock=clock)
    with TestClient(app) as test_client:
        yield test_client
