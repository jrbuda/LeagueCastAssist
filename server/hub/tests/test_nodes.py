"""The node list from the orchestrator (contract §5.3), with the orchestrator mocked."""

from __future__ import annotations

import logging
import time
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from test_claims import ALICE, BOB, CH1, CH2, headers

READ_TOKEN = "made-up-read-token-0123456789abcdef"


def node(name: str, role: str = "pov", enabled: bool = True) -> dict:
    return {"id": 1, "name": name, "role": role, "enabled": enabled, "healthy": False}


class Orchestrator:
    def __init__(self) -> None:
        self.nodes = [node("node1"), node("node2")]
        self.answer: httpx.Response | Exception | None = None
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer or httpx.Response(200, json={"nodes": self.nodes})


@pytest.fixture
def orchestrator() -> Orchestrator:
    return Orchestrator()


def wait_until(condition) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


@pytest.fixture
def hub(settings, clock, orchestrator):
    clock.now = time.time()
    app = create_app(
        replace(settings, orchestrator_read_token=READ_TOKEN),
        clock=clock,
        orchestrator_transport=httpx.MockTransport(orchestrator),
    )
    with TestClient(app) as client:
        # The first poll runs at start-up; the tests do the later ones themselves.
        wait_until(lambda: offered(client) == ["node1", "node2"])
        yield client


@pytest.fixture
def alice(hub):
    return headers(hub, ALICE, "Alice", "admin")


@pytest.fixture
def bob(hub):
    return headers(hub, BOB, "Bob", "admin")


def rows(client) -> dict[str, dict]:
    doc = client.app.state.claims.resources_doc()
    prefix = "pov-node:"
    return {r["id"].removeprefix(prefix): r for r in doc["resources"] if r["id"].startswith(prefix)}


def offered(client) -> list[str]:
    return [name for name, row in rows(client).items() if row["available"]]


def stale_since(client) -> int | None:
    return client.app.state.claims.resources_doc()["nodes_stale_since"]


def poll(client) -> None:
    client.app.state.nodes.poll()


def claim(client, who, channel, name):
    body = {"channel": channel, "resources": [f"pov-node:{name}"]}
    return client.post("/hub/claims", json=body, headers=who)


def test_nodes_appear_and_can_be_claimed(hub, orchestrator, alice):
    request = orchestrator.requests[0]
    assert str(request.url) == "http://192.168.1.20:8080/nodes"
    assert request.method == "GET"
    assert request.headers["Authorization"] == f"Bearer {READ_TOKEN}"
    assert claim(hub, alice, CH1, "node1").status_code == 201


def test_spare_and_disabled_nodes_are_skipped(hub, orchestrator):
    orchestrator.nodes = [node("node1"), node("node2", enabled=False), node("node3", role="spare")]
    poll(hub)
    assert offered(hub) == ["node1"]
    orchestrator.nodes = [node("node1"), node("node2")]
    poll(hub)
    assert offered(hub) == ["node1", "node2"]


def test_a_removed_node_stays_in_a_live_claim_only(hub, orchestrator, alice, bob):
    claim_id = claim(hub, alice, CH1, "node1").json()["claim"]["id"]
    orchestrator.nodes = [node("node2")]
    poll(hub)
    assert rows(hub)["node1"]["available"] is False
    assert rows(hub)["node1"]["held_by"]["name"] == "Alice"
    renewed = hub.post(f"/hub/claims/{claim_id}/renew", headers=alice)
    assert renewed.status_code == 200
    assert renewed.json()["claim"]["resources"] == ["pov-node:node1"]

    hub.delete(f"/hub/claims/{claim_id}", headers=alice)
    refused = claim(hub, bob, CH2, "node1")
    assert refused.status_code == 404
    assert refused.json()["error"] == "not_found"
    assert "node1" not in rows(hub)


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
        httpx.Response(401, json={"detail": "no"}),
        httpx.Response(302, headers={"Location": "http://elsewhere/"}),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"nodes": [{"name": "node1"}]}),
        httpx.Response(200, json={"nodes": None}),
    ],
    ids=["down", "slow", "401", "redirect", "html", "list", "no-role", "null"],
)
def test_a_failure_keeps_the_list_until_recovery(hub, orchestrator, clock, answer):
    assert stale_since(hub) is None
    first_failure = int(clock.now)
    orchestrator.answer = answer
    poll(hub)
    clock.advance(60)
    poll(hub)
    assert stale_since(hub) == first_failure
    assert offered(hub) == ["node1", "node2"]

    orchestrator.answer = None
    poll(hub)
    assert stale_since(hub) is None
    assert offered(hub) == ["node1", "node2"]


def test_no_nodes_at_all_is_an_answer(hub, orchestrator):
    orchestrator.nodes = []
    poll(hub)
    assert offered(hub) == [] and stale_since(hub) is None


def test_without_a_token_nothing_is_asked(settings, clock, orchestrator, caplog):
    app = create_app(
        settings, clock=clock, orchestrator_transport=httpx.MockTransport(orchestrator)
    )
    with caplog.at_level(logging.WARNING), TestClient(app) as client:
        wait_until(lambda: "HUB_ORCHESTRATOR_READ_TOKEN is not set" in caplog.text)
        assert offered(client) == []
    assert orchestrator.requests == []


def test_the_token_is_never_logged(settings, clock, orchestrator, caplog, tmp_path):
    # A line break makes the HTTP library quote the whole header in its error.
    broken = READ_TOKEN + "\nx"
    with caplog.at_level(logging.DEBUG):
        for token, transport in (
            (READ_TOKEN, httpx.MockTransport(orchestrator)),
            (broken, httpx.HTTPTransport()),
        ):
            with_token = replace(
                settings, orchestrator_read_token=token, orchestrator_url="http://127.0.0.1:9"
            )
            app = create_app(with_token, clock=clock, orchestrator_transport=transport)
            with TestClient(app) as client:
                poll(client)
                orchestrator.answer = httpx.ConnectError(f"failed with Bearer {token}")
                poll(client)
            assert READ_TOKEN not in repr(with_token)
    assert "node list is unavailable: ConnectError" in caplog.text
    logged = caplog.text + "".join(f.read_text() for f in (tmp_path / "logs").iterdir())
    assert READ_TOKEN not in logged
