"""Switching the machines on and off (contract §11.6), in a pretend rack with a pretend clock."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from test_claims import ALICE, BOB, CH1, CH2, headers

BOX = "192.168.1.20"
TOKEN = "made-up-power-token-0123456789abcdef"
MACS = {"box": "00:00:00:00:00:20", "node1": "00:00:00:00:00:31",
        "node2": "00:00:00:00:00:32", "node3": "00:00:00:00:00:33"}  # fmt: skip
HOSTS = {BOX: "box", "10.0.0.1": "node1", "10.0.0.2": "node2", "10.0.0.3": "node3"}
NODES = ("node1", "node2", "node3")
BOOT, READY, HALT = 40, 90, 20  # seconds until SSH answers, until ready, until off
INSTALL = 600  # seconds of installing before the update restarts the machine
MIN = 60


class Rack:
    """The real machines, as far as the hub can see them."""

    def __init__(self, clock) -> None:
        self.clock = clock
        self.started: dict[str, float | None] = dict.fromkeys(MACS)
        self.halting: dict[str, float] = {}
        self.busy: dict[str, str] = {}
        self.dead: set[str] = set()
        self.silent = False  # the orchestrator hangs
        self.acted: float | None = None
        self.packets: list[str] = []
        self.offs: list[str] = []
        self.refuse = False
        self.updates: dict[str, dict] = {}
        self.asked: list[tuple[str, str]] = []
        self.breaks: dict[str, str] = {}  # what goes wrong with whose update
        self.cannot_update = 0  # the HTTP status instead

    def up(self, name: str) -> bool:
        if name in self.halting and self.clock() >= self.halting[name]:
            del self.halting[name]
            self.started[name] = None
        since = self.started[name]
        return since is not None and self.clock() - since >= BOOT

    def ready(self, name: str) -> bool:
        return self.up(name) and self.clock() - self.started[name] >= READY

    def on(self, *names: str) -> None:
        for name in names:
            self.started[name] = self.clock() - 3600

    def wake(self, mac: str) -> None:
        name = {v: k for k, v in MACS.items()}[mac]
        self.packets.append(name)
        self.up(name)
        if self.started[name] is None and name not in self.dead:
            self.started[name] = self.clock()

    def probe(self, host: str) -> bool:
        return self.up(HOSTS[host])

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if not self.ready("box") or self.silent:
            raise httpx.ConnectError("no answer")
        if request.url.path == "/nodes":
            rows = [{"name": n, "role": "pov", "enabled": True} for n in NODES]
            return httpx.Response(200, json={"nodes": rows})
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        if request.url.path == "/power":
            hosts = {v: k for k, v in HOSTS.items()}
            ago = None if self.acted is None else self.clock() - self.acted
            rows = [{"name": n, "host": hosts[n], "mac": MACS[n], "on": self.up(n),
                     "ready": self.ready(n), "busy": self.why_busy(n),
                     "update": self.update(n)} for n in NODES]  # fmt: skip
            return httpx.Response(
                200, json={"busy": self.why_busy("box"), "acted_seconds_ago": ago, "nodes": rows,
                           "update": self.update("box")}
            )  # fmt: skip
        body = json.loads(request.content)
        name = body["node"] or "box"
        if request.url.path == "/power/update":
            return self.order(name, body["action"])
        assert request.url.path == "/power/off"
        if self.refuse or self.why_busy(name):
            return httpx.Response(409, json={"detail": "in use"})
        assert name != "box" or not any(self.up(n) for n in NODES), "the nodes go first"
        self.offs.append(name)
        self.halting[name] = self.clock() + HALT
        return httpx.Response(202, json={"ok": True})

    def why_busy(self, name: str) -> str | None:
        running = (self.update(name) or {}).get("state") == "running"
        return self.busy.get(name) or ("its weekly update is running" if running else None)

    def order(self, name: str, action: str) -> httpx.Response:
        if self.cannot_update:
            return httpx.Response(self.cannot_update)
        if not self.up(name):
            return httpx.Response(502)
        self.asked.append((name, action))
        if action == "start":
            assert not self.why_busy(name)
            assert name != "box" or not any(self.up(n) for n in NODES), "the nodes go first"
            self.updates[name] = {
                "state": "running", "phase": "installing", "started_at": int(self.clock()),
            }  # fmt: skip
        elif self.why_busy(name):
            self.updates[name]["stop"] = True
        return httpx.Response(202)

    def update(self, name: str) -> dict | None:
        """How the update goes: installing, one restart, done."""
        now = self.updates.get(name)
        if not now or not self.up(name) or now["state"] != "running":
            return now if now and self.up(name) else None
        wrong = self.breaks.get(name)
        if now["phase"] == "restarting":
            now.update(state="ok", phase="")
        elif self.clock() - now["started_at"] >= INSTALL and wrong != "endless":
            if now.get("stop"):
                now.update(state="stopped", phase="", detail="a producer needed the machine")
            elif wrong and wrong != "gone":
                now.update(state="failed", phase="", detail=wrong)
            else:
                now["phase"] = "restarting"
                self.started[name] = None if wrong == "gone" else self.clock()
                if wrong == "gone":
                    self.dead.add(name)
                return None
        return now


class Lab:
    def __init__(self, client, clock, rack) -> None:
        self.client, self.clock, self.rack = client, clock, rack
        self.power = client.app.state.power
        self.claims: dict[str, dict] = {}
        self.hub_down = False

    def run(self, seconds: float, step: int = 15) -> None:
        """Let time pass: LCA renews, the hub does its rounds."""
        for _ in range(int(seconds // step)):
            self.clock.advance(step)
            for claim_id, who in list(self.claims.items()):
                if (
                    self.client.post(f"/hub/claims/{claim_id}/renew", headers=who).status_code
                    != 200
                ):
                    del self.claims[claim_id]
            self.power.tick()

    def claim(self, who, *resources: str, channel: str = CH1) -> str:
        body = {"channel": channel, "resources": list(resources)}
        answer = self.client.post("/hub/claims", json=body, headers=who)
        assert answer.status_code == 201, answer.text
        claim_id = answer.json()["claim"]["id"]
        self.claims[claim_id] = who
        self.power.tick()
        return claim_id

    def close_lca(self, claim_id: str) -> None:
        who = self.claims.pop(claim_id)
        assert self.client.delete(f"/hub/claims/{claim_id}", headers=who).status_code == 200

    def states(self) -> dict[str, str]:
        doc = self.client.app.state.claims.resources_doc()["power"]
        return {m["name"].replace(BOX, "box"): m["state"] for m in doc["machines"]}

    def off_at(self, name: str):
        doc = self.client.app.state.claims.resources_doc()["power"]
        return next(m["off_at"] for m in doc["machines"] if m["name"] == name)

    def log(self, action: str) -> list[dict]:
        folder = self.client.app.state.settings.audit_dir
        from pathlib import Path

        lines = [
            x for f in sorted(Path(folder).glob("*.jsonl")) for x in f.read_text().splitlines()
        ]
        return [r for r in map(json.loads, lines) if r["action"] == action]


def build(settings, clock, mode="on", **more):
    rack = Rack(clock)
    made = replace(
        settings, power_mode=mode, orchestrator_url=f"http://{BOX}:8080",
        orchestrator_power_token=TOKEN, orchestrator_mac=MACS["box"], superadmins=(ALICE,), **more,
    )  # fmt: skip
    app = create_app(
        made, clock=clock, orchestrator_transport=httpx.MockTransport(rack),
        wake=rack.wake, probe=rack.probe,
    )  # fmt: skip

    async def by_hand() -> None:
        """The tests do every round themselves."""

    app.state.power.run = by_hand
    return app, rack


@pytest.fixture(autouse=True)
def long_sign_in(monkeypatch):
    """The pretend hours pass without LCA's token refresh."""
    monkeypatch.setattr("app.tokens.ACCESS_TTL", 30 * 24 * 3600)


@pytest.fixture
def lab(settings, clock):
    app, rack = build(settings, clock)
    with TestClient(app) as client:
        # It has seen the rack before: it knows the nodes, and then all was switched off.
        rack.on("box", *NODES)
        app.state.nodes._store(set(NODES))
        app.state.power.tick()
        rack.started = dict.fromkeys(MACS)
        app.state.power.tick()
        yield Lab(client, clock, rack)


@pytest.fixture
def alice(lab):
    return headers(lab.client, ALICE, "Alice", "admin")


@pytest.fixture
def bob(lab):
    return headers(lab.client, BOB, "Bob", "admin")


THREE = ("threeview", "pov-node:node1", "pov-node:node2", "pov-node:node3")
ALL_ON = dict.fromkeys(("box", *NODES), "on")
ALL_OFF = dict.fromkeys(("box", *NODES), "off")


def test_a_claim_wakes_what_it_needs_side_by_side(lab, alice):
    assert lab.states() == ALL_OFF
    lab.claim(alice, *THREE)
    assert set(lab.rack.packets) == set(MACS)
    assert set(lab.states().values()) == {"starting"}
    lab.run(READY + 15)
    assert lab.states() == ALL_ON
    assert not lab.log("power.failed")


def test_nodes_nobody_claimed_stay_off(lab, alice):
    lab.claim(alice, f"autostream:{CH1}", "pov-node:node2")
    lab.run(2 * MIN)
    assert lab.states() == ALL_OFF | {"box": "on", "node2": "on"}


def test_voicebots_and_overlays_wake_nothing(lab, alice):
    lab.claim(alice, "voicebots", f"overlay:{CH1}")
    lab.run(2 * 60 * MIN)
    assert lab.rack.packets == []
    assert len(lab.claims) == 1  # and nobody asks that producer anything


def test_an_open_lca_keeps_them_on_and_closing_it_starts_the_countdown(lab, alice):
    claim = lab.claim(alice, *THREE)
    lab.run(50 * MIN)
    assert lab.states() == ALL_ON and lab.off_at("node1") is None
    lab.close_lca(claim)
    lab.run(29 * MIN)
    assert lab.rack.offs == [] and lab.off_at("node1") is not None
    lab.run(3 * MIN)
    assert sorted(lab.rack.offs) == ["box", *NODES] and lab.rack.offs[-1] == "box"
    lab.run(2 * MIN)
    assert lab.states() == ALL_OFF
    lab.run(60 * MIN)
    assert len(lab.rack.offs) == 4 and set(lab.rack.packets) == set(MACS)


def test_a_crashed_lca_is_noticed(lab, alice):
    lab.claim(alice, *THREE)
    lab.run(5 * MIN)
    lab.claims.clear()  # it never says goodbye
    lab.run(36 * MIN)
    assert lab.states() == ALL_OFF


def test_a_new_claim_stops_the_countdown(lab, alice, bob):
    first = lab.claim(alice, *THREE)
    lab.run(5 * MIN)
    lab.close_lca(first)
    lab.run(29 * MIN)
    second = lab.claim(bob, *THREE)
    lab.run(10 * MIN)
    assert lab.rack.offs == []
    lab.close_lca(second)
    lab.run(29 * MIN)
    assert lab.rack.offs == []


def test_a_game_without_a_claim_is_finished_first(lab, alice):
    claim = lab.claim(alice, *THREE)
    lab.run(5 * MIN)
    lab.rack.busy = {"node1": "a game is on its screen"}
    lab.close_lca(claim)
    lab.run(90 * MIN)
    assert "node1" not in lab.rack.offs and "box" not in lab.rack.offs
    assert {"node2", "node3"} <= set(lab.rack.offs)
    lab.rack.busy = {}
    lab.run(29 * MIN)
    assert "node1" not in lab.rack.offs
    lab.run(4 * MIN)
    assert lab.rack.offs[-2:] == ["node1", "box"]


def test_the_orchestrators_own_work_keeps_its_machine_on(lab, alice):
    claim = lab.claim(alice, *THREE)
    lab.run(5 * MIN)
    lab.rack.busy = {"box": "an autostream is running"}
    lab.close_lca(claim)
    lab.run(90 * MIN)
    assert "box" not in lab.rack.offs


def test_a_refusal_starts_a_full_countdown(lab, alice):
    claim = lab.claim(alice, *THREE)
    lab.run(5 * MIN)
    lab.close_lca(claim)
    lab.rack.refuse = True
    lab.run(31 * MIN)
    assert lab.rack.offs == []
    assert {r["result"] for r in lab.log("power.off")} == {"service_busy"}
    lab.rack.refuse = False
    lab.run(25 * MIN)
    assert lab.rack.offs == []
    lab.run(8 * MIN)
    assert lab.states() == ALL_OFF


def test_nothing_goes_off_while_the_hub_cannot_see(lab, alice):
    claim = lab.claim(alice, *THREE)
    lab.run(5 * MIN)
    lab.close_lca(claim)
    lab.run(29 * MIN)
    lab.rack.silent = True
    lab.run(3 * 60 * MIN)
    lab.rack.silent = False
    lab.run(29 * MIN)
    assert lab.rack.offs == []  # it has to see a full half hour itself
    lab.run(3 * MIN)
    assert len(lab.rack.offs) == 4


def test_a_restarted_hub_begins_with_a_full_countdown(settings, clock):
    app, rack = build(settings, clock)
    rack.on("box", *NODES)
    with TestClient(app) as client:
        fresh = Lab(client, clock, rack)
        fresh.run(29 * MIN)
        assert rack.offs == []
        fresh.run(4 * MIN)
        assert len(rack.offs) == 4
        assert rack.packets == []


def test_a_claim_while_they_go_down_brings_them_back(lab, alice):
    first = lab.claim(alice, *THREE)
    lab.run(5 * MIN)
    lab.close_lca(first)
    while not lab.rack.offs:
        lab.run(15)
    assert lab.states()["node1"] == "stopping"
    lab.claim(alice, *THREE)
    lab.run(5 * MIN)
    assert lab.states() == ALL_ON


def test_a_machine_that_does_not_start_is_named_and_tried_again(lab, alice):
    lab.rack.dead = {"node2"}
    lab.claim(alice, *THREE)
    lab.run(9 * MIN)
    assert lab.states()["node2"] == "starting"
    lab.run(2 * MIN)
    assert lab.states() == ALL_ON | {"node2": "failed"}
    assert [r["target"] for r in lab.log("power.failed")] == ["node2"]
    lab.rack.dead = set()
    lab.run(3 * MIN)
    assert lab.states() == ALL_ON


def test_a_node_somebody_switched_on_by_hand_goes_off_again(lab):
    lab.rack.on("node3")
    lab.run(29 * MIN)
    assert lab.rack.packets == []
    lab.run(70 * MIN)  # the box is woken to look at it, and both go
    assert lab.states() == ALL_OFF
    assert lab.rack.offs == ["node3", "box"]


# -- claims that do nothing ----------------------------------------------------


def renewed(lab, claim_id: str, who) -> dict:
    return lab.client.post(f"/hub/claims/{claim_id}/renew", headers=who).json()


def test_an_idle_holder_is_asked_and_loses_only_the_nodes(lab, alice):
    claim = lab.claim(alice, "voicebots", *THREE)
    lab.run(59 * MIN)
    assert renewed(lab, claim, alice)["claim"]["answer_by"] is None
    lab.run(4 * MIN)  # the hour begins when the machines are up
    assert renewed(lab, claim, alice)["claim"]["answer_by"] > lab.clock()
    lab.run(5 * MIN)
    left = renewed(lab, claim, alice)
    assert left["claim"]["resources"] == ["voicebots"]
    assert left["claim"]["answer_by"] is None and set(left["claim_tokens"]) == {"voicebots"}
    assert len(lab.log("claim.idle_release")) == 1
    lab.run(34 * MIN)
    assert lab.states() == ALL_OFF


def test_an_answer_gives_another_hour(lab, alice, bob):
    claim = lab.claim(alice, *THREE)
    lab.run(63 * MIN)
    assert renewed(lab, claim, alice)["claim"]["answer_by"] is not None
    path = f"/hub/claims/{claim}/still-here"
    assert lab.client.post(path, headers=bob).status_code == 403
    answer = lab.client.post(path, headers=alice)
    assert answer.status_code == 200 and answer.json()["claim"]["answer_by"] is None
    lab.run(58 * MIN)
    assert renewed(lab, claim, alice)["claim"]["answer_by"] is None
    lab.run(10 * MIN)
    assert lab.log("claim.idle_release")


def test_a_claim_of_only_nodes_ends(lab, alice):
    claim = lab.claim(alice, *THREE)
    lab.run(67 * MIN)
    answer = lab.client.post(f"/hub/claims/{claim}/renew", headers=alice)
    assert answer.status_code == 410 and "idle" in answer.json()["detail"]


def test_games_and_producers_at_work_are_not_asked(lab, alice):
    claim = lab.claim(alice, *THREE)
    lab.run(30 * MIN)
    lab.rack.busy = {"node1": "a game is on its screen"}
    lab.run(3 * 60 * MIN)
    assert renewed(lab, claim, alice)["claim"]["answer_by"] is None
    lab.rack.busy = {}
    lab.run(50 * MIN)
    lab.rack.acted = lab.clock()
    lab.run(50 * MIN)
    assert renewed(lab, claim, alice)["claim"]["answer_by"] is None


def test_somebody_elses_game_does_not_count(lab, alice, bob):
    mine = lab.claim(alice, f"autostream:{CH1}", "pov-node:node1")
    lab.claim(bob, f"autostream:{CH2}", "pov-node:node2", channel=CH2)
    lab.rack.busy = {"node2": "an autostream is running", "box": "an autostream is running"}
    lab.run(62 * MIN)
    assert renewed(lab, mine, alice)["claim"]["answer_by"] is not None


# -- hold, update, watch, off -----------------------------------------------------


def test_a_superadmin_can_hold_them_on(lab, alice, bob):
    path = "/hub/owner/power/hold"
    assert lab.client.put(path, json={"hours": 2}, headers=bob).status_code == 403
    for wrong in (-1, 25, "2", None, True):
        assert lab.client.put(path, json={"hours": wrong}, headers=alice).status_code == 400
    held = lab.client.put(path, json={"hours": 2}, headers=alice).json()["held_until"]
    assert held == int(lab.clock() + 2 * 3600)
    lab.run(119 * MIN)
    assert lab.states() == ALL_ON
    lab.run(35 * MIN)
    assert lab.states() == ALL_OFF
    lab.client.put(path, json={"hours": 5}, headers=alice)
    assert lab.client.put(path, json={"hours": 0}, headers=alice).json()["held_until"] is None
    assert [r["detail"] for r in lab.log("power.hold")] == ["2 h", "5 h", "ended"]


def at(day: int, hour: int, minute: int) -> float:
    return datetime(2026, 12, day, hour, minute, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()


def update_of(lab, name: str) -> tuple:
    doc = lab.client.app.state.claims.resources_doc()["power"]
    row = next(m for m in doc["machines"] if m["name"].replace(BOX, "box") == name)
    return row["updated_at"], row["update_error"]


def started(lab) -> list[str]:
    return [name for name, action in lab.rack.asked if action == "start"]


def test_the_weekly_update(lab):
    lab.clock.now = at(24, 4, 0)  # a Thursday
    lab.run(29 * MIN)
    assert lab.rack.packets == [] and update_of(lab, "node1") == (None, None)
    lab.run(5 * MIN)
    assert set(lab.rack.packets) == set(MACS)
    assert lab.states() == dict.fromkeys(NODES, "updating") | {"box": "on"}
    lab.run(14 * MIN)  # installed, restarted, and off without the 30 minutes
    assert lab.states() == ALL_OFF | {"box": "updating"}
    lab.run(15 * MIN)
    assert lab.states() == ALL_OFF
    assert started(lab) == [*NODES, "box"]
    assert lab.rack.offs[-1] == "box" and sorted(lab.rack.offs) == ["box", *NODES]
    for name in ("box", *NODES):
        when, error = update_of(lab, name)
        assert error is None and at(24, 4, 30) < when < at(24, 5, 5)
    assert not lab.log("power.failed")
    lab.rack.packets.clear()
    lab.run(6 * 24 * 60 * MIN, step=900)
    assert lab.rack.packets == []
    lab.run(25 * 60 * MIN, step=60)
    assert started(lab) == [*NODES, "box"] * 2


def test_a_claim_ends_the_update(lab, alice):
    lab.clock.now = at(24, 4, 30)
    lab.run(5 * MIN)
    claim = lab.claim(alice, *THREE)
    assert [a for a in lab.rack.asked if a[1] == "stop"] == [(n, "stop") for n in NODES]
    assert lab.states() == dict.fromkeys(NODES, "updating") | {"box": "on"}  # it ends its step
    lab.run(12 * MIN)
    assert lab.states() == ALL_ON
    assert "box" not in started(lab)
    lab.rack.acted = lab.clock() + 2 * 3600
    lab.run(3 * 60 * MIN)
    assert lab.states() == ALL_ON
    lab.close_lca(claim)
    lab.run(29 * MIN)
    assert lab.rack.offs == []
    assert update_of(lab, "node1") == (None, "a producer needed the machines")


def test_a_claim_during_the_restart_is_told_later(lab, alice):
    lab.clock.now = at(24, 4, 30)
    while lab.rack.updates.get("node1", {}).get("phase") != "restarting":
        lab.run(15)
    lab.claim(alice, *THREE)
    lab.run(3 * MIN)
    assert lab.states() == ALL_ON
    assert not lab.log("power.failed")


def test_a_missed_update_is_made_up_for(lab, alice):
    lab.clock.now = at(24, 4, 15)
    claim = lab.claim(alice, f"autostream:{CH1}", "pov-node:node1")
    lab.run(20 * MIN)
    lab.close_lca(claim)
    lab.run(60 * MIN)
    assert "node2" not in lab.rack.packets
    assert update_of(lab, "node2") == (None, "the machines were in use")
    lab.run(23 * 60 * MIN + 30 * MIN)
    assert started(lab) == [*NODES, "box"]
    assert update_of(lab, "node2")[1] is None
    lab.run(48 * 60 * MIN, step=60)
    assert len(started(lab)) == 4


@pytest.mark.parametrize(
    ("wrong", "said", "minutes"),
    [("Windows could not install: KB1", "KB1", 60), ("gone", "did not come back", 80),
     ("endless", "2 hours", 135)],
)  # fmt: skip
def test_only_what_failed_is_repeated(lab, wrong, said, minutes):
    lab.rack.breaks = {"node2": wrong}
    lab.clock.now = at(24, 4, 30)
    lab.run(minutes * MIN)
    assert said in update_of(lab, "node2")[1]
    assert update_of(lab, "node1")[1] is None
    # Nothing is ever switched off in the middle of an installation.
    assert ("node2" in lab.rack.offs) == (wrong.startswith("Windows"))
    lab.rack.breaks, lab.rack.dead = {}, set()
    lab.rack.asked.clear()
    lab.run(24 * 60 * MIN)
    assert started(lab) == (["node2", "box"] if wrong == "endless" else ["node2"])
    assert update_of(lab, "node2")[1] is None
    assert lab.states() == ALL_OFF


def test_a_machine_that_does_not_start_does_not_hold_up_the_others(lab):
    lab.rack.dead = {"node3"}
    lab.clock.now = at(24, 4, 30)
    lab.run(45 * MIN)
    assert started(lab) == ["node1", "node2", "box"]
    assert update_of(lab, "node3") == (None, "it does not switch on")
    assert lab.states() == ALL_OFF


def test_an_orchestrator_that_cannot_update_is_named(lab):
    lab.rack.cannot_update = 502
    lab.clock.now = at(24, 4, 30)
    lab.run(15 * MIN)
    assert "HTTP 502" in update_of(lab, "node1")[1]
    assert lab.states() == ALL_OFF


def test_watch_mode_only_writes_it_down(settings, clock):
    app, rack = build(settings, clock, mode="watch")
    rack.on("box", *NODES)
    with TestClient(app) as client:
        app.state.nodes._store(set(NODES))
        watched = Lab(client, clock, rack)
        watched.run(80 * MIN)
        assert rack.offs == [] and rack.packets == []
        would = watched.log("power.off")
        assert sorted(r["target"] for r in would) == ["node1", "node2", "node3"]
        assert {r["result"] for r in would} == {"watch"}
        rack.started = dict.fromkeys(MACS)
        watched.claim(headers(client, ALICE, "Alice", "admin"), *THREE)
        watched.run(10 * MIN)
        assert rack.packets == []
        assert len(watched.log("power.wake")) == 4


def test_switched_off_by_default(settings, clock):
    app = create_app(settings, clock=clock)
    with TestClient(app) as client:
        assert client.app.state.claims.resources_doc()["power"] == {
            "machines": [], "held_until": None,
        }  # fmt: skip
        owner = replace(settings, superadmins=(ALICE,))
        app.state.power.settings = owner
        app.state.power.tick()


def test_the_node_list_is_not_stale_while_the_machine_is_off(lab):
    lab.client.app.state.nodes.poll()
    doc = lab.client.app.state.claims.resources_doc()
    assert doc["nodes_stale_since"] is None
    assert [r["available"] for r in doc["resources"] if r["id"].startswith("pov-node:")] == [
        True
    ] * 3


def test_no_secret_reaches_the_log(lab, alice, caplog):
    claim = lab.claim(alice, *THREE)
    lab.run(5 * MIN)
    lab.close_lca(claim)
    lab.rack.silent = True
    lab.run(40 * MIN)
    assert TOKEN not in caplog.text
