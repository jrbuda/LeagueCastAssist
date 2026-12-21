from __future__ import annotations

import json
import logging

import pytest
from fastapi.testclient import TestClient

from app import audit
from app.audit import AuditLog
from app.main import create_app
from conftest import T0


@pytest.mark.parametrize(
    "field", ["token", "claim_token", "refresh_TOKEN", "client_secret", "Password", "secrets"]
)
def test_secret_named_fields_are_refused(tmp_path, clock, field):
    log = AuditLog(str(tmp_path), clock=clock)
    with pytest.raises(ValueError):
        log.write(action="auth.sign_in", **{field: "x"})
    assert list(tmp_path.iterdir()) == []


def test_write_appends_json_lines_by_utc_date(tmp_path, clock):
    log = AuditLog(str(tmp_path), clock=clock)
    log.write(actor_id="1", action="claim.create", result="ok")
    log.write(actor_id="1", action="claim.release", result="ok")
    lines = (tmp_path / "audit-2026-12-11.jsonl").read_text().splitlines()
    first = json.loads(lines[0])
    assert list(first)[0] == "ts"
    assert first["ts"].endswith("Z")
    assert [json.loads(line)["action"] for line in lines] == ["claim.create", "claim.release"]


def test_retention_deletes_files_older_than_90_days(tmp_path, clock):
    log = AuditLog(str(tmp_path), clock=clock)  # today is 2026-12-11
    (tmp_path / "audit-2026-09-11.jsonl").write_text("{}\n")  # 91 days old
    (tmp_path / "audit-2026-09-12.jsonl").write_text("{}\n")  # 90 days old
    (tmp_path / "notes.txt").write_text("keep")
    assert log.prune() == ["audit-2026-09-11.jsonl"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["audit-2026-09-12.jsonl", "notes.txt"]


def test_app_start_prunes_and_configures_audit(settings, clock, tmp_path):
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    (audit_dir / "audit-2026-09-01.jsonl").write_text("{}\n")
    with TestClient(create_app(settings, clock=clock)):
        assert not (audit_dir / "audit-2026-09-01.jsonl").exists()
        audit.write(actor_id="1", action="claim.create", result="ok")
    assert (audit_dir / "audit-2026-12-11.jsonl").exists()
    assert clock() == T0


def test_signed_tokens_never_reach_the_log(settings, clock, tmp_path):
    with TestClient(create_app(settings, clock=clock)) as client:
        token = client.app.state.keys.sign({"sub": "1"})
        client.get("/hub/health")
        client.get("/hub/.well-known/jwks.json")
    logging.getLogger("lca.hub").handlers.clear()
    text = (tmp_path / "logs" / "hub.log").read_text()
    assert "started" in text
    assert token not in text
