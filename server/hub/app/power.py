"""Switching the nodes and the orchestrator's machine on and off (contract §11.6).

``tick`` runs every 15 s and after every claim write. It looks at the machines, compares
them with the live claims, wakes what is needed and switches off what nobody has used for
30 minutes. Everything it is unsure about stays on. What it remembers is lost with a
restart on purpose: a hub that has just started begins with a full countdown.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from .audit import AuditLog
from .claims import Actor, ClaimStore, kind_of, needs_machines
from .config import Settings
from .db import Database

log = logging.getLogger("lca.hub")

TICK_EVERY = 15.0
HTTP_TIMEOUT = 20.0  # the orchestrator asks every node before it answers
UNUSED_SECONDS = 30 * 60
WAKE_AGAIN_SECONDS = 30
FAILED_SECONDS = 10 * 60
STOPPING_SECONDS = 3 * 60  # after this a machine that still runs has not obeyed
IDLE_SECONDS = 60 * 60
ANSWER_SECONDS = 5 * 60
MAX_HOLD_HOURS = 24

UPDATE_ZONE = "America/Los_Angeles"
UPDATE_WEEKDAY = 3  # Thursday
UPDATE_START = (4, 30)
UPDATE_LATEST_START = 60 * 60  # a hub that was down at 04:30 may still start it
UPDATE_SECONDS = 2 * 60 * 60
UPDATE_BEGIN_SECONDS = 5 * 60  # the update must show up this soon after it was asked for
UPDATE_AWAY_SECONDS = 30 * 60  # Windows may work on updates for a while during its restart
UPDATE_LEAGUE_SECONDS = 45 * 60  # League downloads its own update when it starts

MODES = ("off", "watch", "on")
UNKNOWN = "nobody can tell what it is doing"
HUB = Actor(user_id="hub", name="Hub", scopes=(), server="", via="hub")


def send_wake(mac: str) -> None:
    """A burst of Wake-on-LAN packets to the whole LAN."""
    packet = b"\xff" * 6 + bytes.fromhex(mac.replace(":", "").replace("-", "")) * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(3):
            for port in (9, 7):
                sock.sendto(packet, ("255.255.255.255", port))


def answers(host: str) -> bool:
    """Whether a system runs there: its SSH port is open long before its services."""
    try:
        socket.create_connection((host, 22), timeout=3).close()
    except ConnectionRefusedError:
        return True
    except OSError:
        return False
    return True


def _dict(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


@dataclass
class Machine:
    name: str
    host: str
    mac: str = ""
    # What the last look showed.
    on: bool = False
    ready: bool = False
    busy: str | None = UNKNOWN
    # What the hub is doing about it.
    was_ready: bool = False
    waking_since: float | None = None
    last_packet: float = 0.0
    failed: bool = False
    stopping_since: float | None = None
    unused_since: float | None = None
    told: str = ""  # the last thing watch mode logged, so that it says it once
    # The weekly update.
    update: dict[str, Any] | None = None  # what the machine says about it
    asked_since: float | None = None  # the hub has started it and waits for the result
    before: Any = None  # ``started_at`` of the update before
    away_since: float | None = None
    ready_by: float | None = None
    told_to_stop: bool = False

    def updating(self) -> bool:
        return self.asked_since is not None or (
            self.update is not None and self.update.get("state") == "running"
        )

    def state(self, now: float) -> str:
        if self.stopping_since is not None:
            return "stopping"
        if self.updating():
            return "updating"
        if self.failed:
            return "failed"
        if self.waking_since is not None:
            return "starting"
        return "on" if self.on else "off"


class Power:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        claims: ClaimStore,
        audit_log: AuditLog,
        http: httpx.Client,
        clock: Callable[[], float],
        on_change: Callable[[], None] = lambda: None,
        *,
        wake: Callable[[str], None] = send_wake,
        probe: Callable[[str], bool] = answers,
    ) -> None:
        self.db = db
        self.settings = settings
        self.claims = claims
        self.audit_log = audit_log
        self.http = http
        self.clock = clock
        self.on_change = on_change
        self.wake = wake
        self.probe = probe
        self.mode = settings.power_mode if settings.power_mode in MODES else "off"
        host = urlsplit(settings.orchestrator_url).hostname or ""
        self.box = Machine(host, host, settings.orchestrator_mac)
        self.nodes: dict[str, Machine] = {}
        self._active: dict[str, float] = {}  # claim id -> when it last did something
        self._update_until: float | None = None
        self._to_update: set[str] = set()  # in this round, and not settled yet
        self._looked = False  # the orchestrator answered in this tick
        self._doc: dict[str, Any] = {"machines": [], "held_until": None}
        self._poked = threading.Event()
        self._stopping = False

    # -- what others see -----------------------------------------------------

    def doc(self) -> dict[str, Any]:
        """The ``power`` part of ``GET /hub/resources``."""
        return self._doc

    def box_may_be_off(self) -> bool:
        """The orchestrator's silence is the hub's own doing, not a fault."""
        return self.mode == "on" and self.box.state(self.clock()) in ("off", "starting", "stopping")

    def poke(self) -> None:
        self._poked.set()

    # -- hold ------------------------------------------------------------------

    def hold(self, actor: Actor, hours: float) -> int | None:
        """Keep everything on for that long; 0 ends it."""
        until = int(self.clock() + hours * 3600) if hours else None
        with self.db.lock:
            if until is None:
                self.db.conn.execute("DELETE FROM meta WHERE key = 'power_hold'")
            else:
                self._remember("power_hold", str(until))
        self._audit("power.hold", "all", f"{hours:g} h" if hours else "ended", actor=actor)
        self.poke()
        return until

    def held_until(self) -> int | None:
        value = self._recall("power_hold")
        return int(value) if value and int(value) > self.clock() else None

    # -- storage and log -------------------------------------------------------

    def _recall(self, key: str) -> str | None:
        with self.db.lock:
            row = self.db.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def _remember(self, key: str, value: str) -> None:
        with self.db.lock:
            self.db.conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def _audit(
        self, action: str, target: str, detail: str = "", result: str = "ok", actor: Actor = HUB
    ) -> None:
        self.audit_log.write(
            actor_id=actor.user_id, actor_name=actor.name, via=actor.via, claim_id=None,
            server=None, channel=None, action=action, target=target, result=result, detail=detail,
        )  # fmt: skip

    # -- looking -----------------------------------------------------------------

    def _load_nodes(self) -> None:
        """The nodes' addresses from last time, for when the orchestrator is off."""
        for name, known in json.loads(self._recall("power_nodes") or "{}").items():
            self.nodes[name] = Machine(name, known["host"], known["mac"])

    def _look(self) -> dict[str, Any] | None:
        """One round over all machines. Returns the orchestrator's answer, if any."""
        try:
            response = self.http.get(
                self.settings.orchestrator_url + "/power", headers=self._headers()
            )
            answer = response.json() if response.status_code == 200 else None
            rows = answer["nodes"] if answer else []
            seen = {
                str(r["name"]): (str(r["host"] or ""), str(r["mac"] or ""), bool(r["on"]),
                                 bool(r["ready"]), r["busy"], _dict(r.get("update")))
                for r in rows
            }  # fmt: skip
            box_busy = answer["busy"] if answer else None
            box_update = _dict(answer.get("update")) if answer else None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError):
            answer, seen, box_busy, box_update = None, {}, None, None
        self._looked = answer is not None
        self.box.update = box_update
        if answer is None:
            self.box.on, self.box.ready, self.box.busy = self.probe(self.box.host), False, UNKNOWN
            for node in self.nodes.values():
                node.on, node.ready, node.busy = self.probe(node.host), False, UNKNOWN
                node.update = None
            return None
        self.box.on, self.box.ready, self.box.busy = True, True, box_busy
        for name in self.nodes.keys() - seen.keys():
            del self.nodes[name]
        for name, (host, mac, on, ready, busy, update) in seen.items():
            node = self.nodes.setdefault(name, Machine(name, host, mac))
            node.host, node.mac, node.on, node.ready, node.busy = host, mac, on, ready, busy
            node.update = update
        known = {n.name: {"host": n.host, "mac": n.mac} for n in self.nodes.values()}
        text = json.dumps(known, sort_keys=True)
        if text != self._recall("power_nodes"):
            self._remember("power_nodes", text)
        return answer

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.settings.orchestrator_power_token}"}

    # -- one round -----------------------------------------------------------------

    def tick(self) -> None:
        if self.mode == "off":
            return
        if not self.nodes:
            self._load_nodes()
        answer = self._look()
        now = self.clock()
        live = self.claims.live()
        self._ask_idle_holders(live, answer, now)

        wanted = {r for claim in live for r in claim.resources if needs_machines(r)}
        claimed_nodes = {r.split(":", 1)[1] for r in wanted if kind_of(r) == "pov-node"}
        held = self.held_until()
        to_update = self._weekly_update(bool(wanted) or held is not None, now)
        everything = held is not None
        machines = [*self.nodes.values(), self.box]
        for node in self.nodes.values():
            self._follow(
                node, everything or node.name in claimed_nodes or node.name in to_update, now
            )
        # A node that nobody wants can only be asked, and switched off, through the box.
        stray = any(n.on and self._due(n, now) for n in self.nodes.values()) and not self.box.on
        self._follow(self.box, everything or bool(wanted) or stray or bool(to_update), now)
        for machine in machines:
            if self._due(machine, now) and self._looked and machine.busy is None:
                if machine is not self.box or not any(n.on for n in self.nodes.values()):
                    self._switch_off(machine, now)
        self._show(held)

    def _show(self, held: int | None) -> None:
        now = self.clock()
        updates = self._updates()
        doc = {
            "machines": [
                {
                    "name": m.name,
                    "state": m.state(now),
                    "off_at": None
                    if self.mode != "on" or m.unused_since is None or m.busy is not None
                    else int(m.unused_since + UNUSED_SECONDS),
                    "updated_at": updates.get(m.name, {}).get("at"),
                    "update_error": updates.get(m.name, {}).get("error"),
                }
                for m in (self.box, *sorted(self.nodes.values(), key=lambda m: m.name))
            ],
            "held_until": held,
        }
        if doc != self._doc:
            self._doc = doc
            self.on_change()

    def _due(self, machine: Machine, now: float) -> bool:
        return machine.unused_since is not None and now - machine.unused_since >= UNUSED_SECONDS

    def _follow(self, machine: Machine, needed: bool, now: float) -> None:
        """Bring one machine's bookkeeping up to date, and wake it if it is needed."""
        if machine.asked_since is not None:  # it restarts by itself, see _step
            machine.unused_since, machine.waking_since, machine.failed = None, None, False
            return
        if not machine.on:
            machine.was_ready, machine.stopping_since = False, None
        elif machine.stopping_since is not None:
            if now - machine.stopping_since < STOPPING_SECONDS:
                return  # on its way down; a claim waits until it is off
            machine.stopping_since = None
            self._audit("power.failed", machine.name, "it did not switch off", "failed")
        machine.was_ready = machine.was_ready or machine.ready

        if needed:
            machine.unused_since = None
            if machine.on and machine.was_ready:
                machine.waking_since, machine.failed, machine.told = None, False, ""
                return
            if machine.waking_since is None:
                if self.mode != "on":
                    if not machine.on:
                        self._tell(machine, "power.wake")
                    return
                machine.waking_since = now
                if not machine.on:
                    self._audit("power.wake", machine.name)
            if not machine.on and now - machine.last_packet >= WAKE_AGAIN_SECONDS:
                self._send_packet(machine, now)
            if not machine.failed and now - machine.waking_since >= FAILED_SECONDS:
                machine.failed = True
                detail = "not ready after 10 minutes" if machine.on else "it does not switch on"
                self._audit("power.failed", machine.name, detail, "failed")
            return

        machine.waking_since, machine.failed = None, False
        # Silence from an orchestrator that runs may hide a game. When its machine is off,
        # nothing can be running, and the countdown of a node that is on goes on.
        in_use = machine.busy is not None and (machine.busy != UNKNOWN or self.box.on)
        if not machine.on or in_use:
            machine.unused_since = None
        elif machine.unused_since is None:
            machine.unused_since = now
        if machine.unused_since is None or machine.told == "power.wake":
            machine.told = ""

    def _send_packet(self, machine: Machine, now: float) -> None:
        machine.last_packet = now
        try:
            self.wake(machine.mac)
        except (OSError, ValueError) as exc:
            log.warning("no wake signal to %s: %s", machine.name, type(exc).__name__)

    def _tell(self, machine: Machine, action: str) -> None:
        """Watch mode: write down what would have happened, once."""
        if machine.told != action:
            machine.told = action
            self._audit(action, machine.name, "watch mode: nothing was done", "watch")

    def _switch_off(self, machine: Machine, now: float) -> None:
        if self.mode != "on":
            return self._tell(machine, "power.off")
        node = None if machine is self.box else machine.name
        try:
            response = self.http.post(
                self.settings.orchestrator_url + "/power/off",
                headers=self._headers(), json={"node": node},
            )  # fmt: skip
            code = response.status_code
        except httpx.HTTPError as exc:
            log.warning("could not switch off %s: %s", machine.name, type(exc).__name__)
            return
        machine.unused_since = None
        if code == 202:
            machine.stopping_since = now
            self._audit("power.off", machine.name)
        else:  # in use after all, or it did not work: a full countdown again
            why = "the orchestrator says it is in use" if code == 409 else f"HTTP {code}"
            self._audit("power.off", machine.name, why, "service_busy" if code == 409 else "failed")

    # -- claims that do nothing ------------------------------------------------------

    def _ask_idle_holders(self, live: list, answer: dict[str, Any] | None, now: float) -> None:
        acted = None if answer is None else answer.get("acted_seconds_ago")
        mine = {}
        for claim in live:
            held = [r for r in claim.resources if needs_machines(r)]
            if not held:
                continue
            names = {r.split(":", 1)[1] for r in held if kind_of(r) == "pov-node"}
            busy = (
                answer is None  # it cannot be told, so nobody is bothered
                or (not names and answer.get("busy") is not None)
                or any(
                    n.busy not in (None, UNKNOWN) for n in self.nodes.values() if n.name in names
                )
            )
            last = mine[claim.id] = self._active.get(claim.id, now)
            if busy:
                last = now
            elif acted is not None:
                last = max(last, now - acted)
            said = self.claims.still_here.pop(claim.id, None)
            if said is not None:
                last = max(last, said)
            mine[claim.id] = last
            asked = self.claims.answer_by.get(claim.id)
            if now - last < IDLE_SECONDS:
                if self.claims.answer_by.pop(claim.id, None) is not None:
                    self.on_change()
            elif asked is None:
                self.claims.answer_by[claim.id] = int(now + ANSWER_SECONDS)
            elif now >= asked:
                self.claims.answer_by.pop(claim.id, None)
                self.claims.release_idle(claim.id)
                claim.resources = [r for r in claim.resources if r not in held]
        self._active = mine
        for gone in self.claims.answer_by.keys() - mine.keys():
            self.claims.answer_by.pop(gone, None)

    # -- the weekly update ---------------------------------------------------------------

    def _updates(self) -> dict[str, dict[str, Any]]:
        """Per machine: ``at`` (it last worked), ``error`` (the newest try did not), ``due``."""
        return json.loads(self._recall("power_updates") or "{}")

    def _note(self, name: str, **what: Any) -> None:
        updates = self._updates()
        updates.setdefault(name, {}).update(what)
        self._remember("power_updates", json.dumps(updates, sort_keys=True))

    def _weekly_update(self, taken: bool, now: float) -> set[str]:
        """One look at the weekly update. Returns the machines that it needs switched on."""
        if self._update_until is None:
            self._begin_update(taken, now)
        elif taken or now >= self._update_until:
            why = "a producer needed the machines" if taken else "it took more than 2 hours"
            for machine in (*self.nodes.values(), self.box):
                if machine.name in self._to_update:
                    self._settle(machine, why, now)
            self._update_until = None
        if self._update_until is None:
            for machine in (*self.nodes.values(), self.box):
                if not machine.updating():
                    machine.told_to_stop = False
                elif not machine.told_to_stop:  # again and again: it may be restarting just now
                    machine.told_to_stop = self._ask_update(machine, "stop") == 202
            return set()
        for node in self.nodes.values():
            if node.name in self._to_update:
                self._step(node, now)
        nodes_left = self._to_update - {self.box.name}
        if not nodes_left and self.box.name in self._to_update:
            if self.box.asked_since is not None or not any(n.on for n in self.nodes.values()):
                self._step(self.box, now)
        if not self._to_update:
            self._update_until = None
            self._off_now(self.box, now)
        return set(self._to_update)

    def _begin_update(self, taken: bool, now: float) -> None:
        """Every morning at 04:30: is anything due? On Thursdays, everything is."""
        local = datetime.fromtimestamp(now, ZoneInfo(UPDATE_ZONE))
        start = local.replace(hour=UPDATE_START[0], minute=UPDATE_START[1], second=0, microsecond=0)
        day = local.date().isoformat()
        if not 0 <= now - start.timestamp() < UPDATE_LATEST_START:
            return
        if self._recall("power_update_day") == day:
            return
        self._remember("power_update_day", day)
        names = [*self.nodes, self.box.name]
        if local.weekday() == UPDATE_WEEKDAY:
            for name in names:
                self._note(name, due=True)
        updates = self._updates()
        due = {name for name in names if updates.get(name, {}).get("due")}
        if not due:
            return
        if self.mode != "on":
            self._audit("power.update", "all", "watch mode: nothing was done", "watch")
            return
        if taken:
            for name in due:
                self._note(name, error="the machines were in use")
            self._audit("power.update", "all", "the machines are in use", "service_busy")
            return
        self._audit("power.update", ", ".join(sorted(due)), "started")
        self._to_update, self._update_until = due, now + UPDATE_SECONDS

    def _ask_update(self, machine: Machine, action: str) -> int:
        node = None if machine is self.box else machine.name
        try:
            return self.http.post(
                self.settings.orchestrator_url + "/power/update",
                headers=self._headers(), json={"node": node, "action": action},
            ).status_code  # fmt: skip
        except httpx.HTTPError as exc:
            log.warning("update of %s: no answer to %s: %s", machine.name, action,
                        type(exc).__name__)  # fmt: skip
            return 0

    def _step(self, machine: Machine, now: float) -> None:
        """Take one machine a step further: start its update, or look how it goes."""
        if machine.asked_since is None:
            if machine.failed and not machine.on:
                self._settle(machine, "it does not switch on", now)
            elif (
                machine.on
                and (machine.ready or machine.failed)  # a restart may be just what it needs
                and machine.busy is None
                and self._looked
            ):
                machine.before = (machine.update or {}).get("started_at")
                code = self._ask_update(machine, "start")
                if code == 202:
                    machine.asked_since, machine.away_since, machine.ready_by = now, None, None
                elif code not in (0, 409):
                    self._settle(machine, f"the update could not be started (HTTP {code})", now)
            return
        if machine.update is None or not machine.on:
            machine.away_since = machine.away_since or now
            away = now - machine.away_since
            if away >= UPDATE_AWAY_SECONDS:
                self._settle(machine, "it did not come back after its restart", now)
            elif away >= FAILED_SECONDS and now - machine.last_packet >= WAKE_AGAIN_SECONDS:
                self._send_packet(machine, now)  # in case it went off instead
            return
        machine.away_since = None
        state = machine.update.get("state")
        if machine.update.get("started_at") == machine.before:
            if now - machine.asked_since >= UPDATE_BEGIN_SECONDS:
                self._settle(machine, "the update did not start", now)
        elif state == "ok":
            machine.ready_by = machine.ready_by or now + UPDATE_LEAGUE_SECONDS
            if machine.ready:
                self._settle(machine, None, now)
            elif now >= machine.ready_by:
                self._settle(machine, "League did not start again", now)
        elif state != "running":
            self._settle(machine, str(machine.update.get("detail") or "it did not work")[:300], now)

    def _settle(self, machine: Machine, error: str | None, now: float) -> None:
        """This machine is through for today."""
        self._to_update.discard(machine.name)
        machine.asked_since = machine.away_since = None
        if error is None:
            self._note(machine.name, at=int(now), error=None, due=False)
        else:
            self._note(machine.name, error=error)
        self._audit("power.update", machine.name, error or "", "failed" if error else "ok")
        self._off_now(machine, now)

    def _off_now(self, machine: Machine, now: float) -> None:
        """It was only on for the update: no 30 minutes on top."""
        if machine.on:
            machine.unused_since = now - UNUSED_SECONDS

    # -- the loop --------------------------------------------------------------------------

    async def run(self) -> None:
        if self.mode == "off":
            if self.settings.power_mode not in MODES:
                log.error("HUB_POWER_MODE must be one of %s", ", ".join(MODES))
            return
        if not self.settings.orchestrator_power_token or not self.settings.orchestrator_mac:
            log.error("HUB_POWER_MODE needs HUB_ORCHESTRATOR_POWER_TOKEN and HUB_ORCHESTRATOR_MAC")
            self.mode = "off"
            return
        log.info("power mode: %s", self.mode)
        while not self._stopping:
            self._poked.clear()
            try:
                await asyncio.to_thread(self.tick)
            except Exception:
                log.exception("power round failed")
            await asyncio.to_thread(self._poked.wait, TICK_EVERY)

    def stop(self) -> None:
        self._stopping = True
        self._poked.set()
