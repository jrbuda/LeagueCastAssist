"""Holding a claim: create, renew every 30 s, change, release (contract §6). No Qt."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from league_cast_assist.hub.client import HubClient
from league_cast_assist.hub.errors import HubError

LOGGER = logging.getLogger(__name__)

RENEW_EVERY = 30.0
RETRY_AFTER = (5.0, 10.0)  # after the first and second failed renew in a row
LOST_AFTER = 90.0  # the hub ends a claim this long after its last renew
TICK = 0.5

NONE = "none"
CLAIMED = "claimed"
RENEW_FAILING = "renew_failing"
ENDED = "ended"


def needs_machines(resource: str) -> bool:
    """Whether a claim on it switches the nodes or the stream server on (contract §11.6)."""
    return resource.split(":", 1)[0] in ("autostream", "threeview", "pov-node")


def resource_label(resource: str) -> str:
    """What people call it."""
    kind, _, name = resource.partition(":")
    return {
        "voicebots": "VoiceBots",
        "overlay": "Overlay",
        "autostream": "AutoStream",
        "threeview": "Three-lane view",
    }.get(kind, name)


class ClaimSession:
    """One claim at a time. ``on_change`` is called, from any thread, after every change."""

    def __init__(
        self,
        client: HubClient,
        on_change: Callable[[], object] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        start_thread: bool = True,
    ) -> None:
        self._client = client
        self._on_change = on_change or (lambda: None)
        self._clock = clock
        self._lock = threading.RLock()
        self.state = NONE
        self.claim: dict[str, Any] | None = None
        self.end_reason = ""
        self.idle_released = False  # the hub took the nodes back: nobody answered (§6.4)
        self.taken: tuple[str, ...] = ()  # and what the user may no longer use
        self._tokens: dict[str, str] = {}
        self._every = RENEW_EVERY
        self._last_good = 0.0
        self._next_at = 0.0
        self._failures = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if start_thread:
            self._thread = threading.Thread(target=self._run, name="hub-claim", daemon=True)
            self._thread.start()

    # ── what is held ───────────────────────────────────────────────────────
    @property
    def live(self) -> bool:
        return self.state in (CLAIMED, RENEW_FAILING)

    @property
    def claim_id(self) -> str | None:
        return self.claim["id"] if self.live and self.claim else None

    @property
    def resources(self) -> tuple[str, ...]:
        return tuple(self.claim["resources"]) if self.live and self.claim else ()

    def holds(self, resource: str) -> bool:
        return resource in self.resources

    def token_for(self, service: str) -> str | None:
        """The newest claim token for that service, while the claim lives.

        Never waits for a renew in progress: with a slow hub that takes longer than the
        overlay relay waits for a publish. ``_tokens`` is replaced, never changed in place.
        """
        tokens = self._tokens
        return tokens.get(service) if self.live else None

    @property
    def answer_by(self) -> int | None:
        """Until when the holder must say that the nodes are still needed."""
        return self.claim.get("answer_by") if self.live and self.claim else None

    # ── changing it ────────────────────────────────────────────────────────
    def still_here(self) -> None:
        """The holder still needs the nodes."""
        with self._lock:
            claim_id = self._require_live()
            try:
                self._adopt(self._client.request("POST", f"/claims/{claim_id}/still-here"))
            except HubError as exc:
                if exc.code == "claim_ended":
                    self._end(exc.detail)
                raise

    def release_machines(self) -> None:
        """Gives back what keeps machines on; the rest of the claim stays."""
        self.change([], [r for r in self.resources if needs_machines(r)])

    def create(self, channel: str, resources: list[str]) -> None:
        with self._lock:
            if self.live:
                raise HubError(0, "already_claimed", "Release your claim first.")
            self.idle_released, self.taken = False, ()
            body = {"channel": channel, "resources": resources}
            try:
                self._adopt(self._client.request("POST", "/claims", json=body))
            except HubError as exc:
                mine = exc.extra.get("claim")
                if exc.code != "already_claimed_by_you" or not isinstance(mine, dict):
                    raise
                # A claim this user made earlier, here or before a restart: take it over.
                self.claim, self._tokens = mine, {}
                self._adopt(self._client.request("POST", f"/claims/{mine['id']}/renew"))

    def change(self, add: list[str], remove: list[str]) -> None:
        with self._lock:
            claim_id = self._require_live()
            self.idle_released, self.taken = False, ()
            body = {"add": add, "remove": remove}
            try:
                reply = self._client.request("PATCH", f"/claims/{claim_id}", json=body)
            except HubError as exc:
                if exc.code == "claim_ended":
                    self._end(exc.detail)
                raise
            if reply["claim"]["resources"]:
                self._adopt(reply)
            else:  # removing everything ends the claim (contract §6.5)
                self._clear()

    def release(self, timeout: float | None = None) -> None:
        """Gives the claim up. If the hub cannot be told, it expires there in 90 s."""
        with self._lock:
            claim_id = self.claim_id
            self._clear()
            if claim_id is None:
                return
            kwargs: dict[str, Any] = {} if timeout is None else {"timeout": timeout}
            try:
                self._client.request("DELETE", f"/claims/{claim_id}", **kwargs)
            except HubError as exc:
                LOGGER.warning("Claim release not confirmed by the hub: %s", exc.code)

    def release_within(self, seconds: float) -> None:
        """For app exit: never waits longer than ``seconds``."""
        if self.claim_id is None:
            return
        worker = threading.Thread(target=self.release, args=(seconds,), daemon=True)
        worker.start()
        worker.join(seconds)

    def close(self) -> None:
        self._stop.set()

    # ── renewing ───────────────────────────────────────────────────────────
    def tick(self) -> None:
        """One step of the renew schedule; the thread calls this twice a second."""
        with self._lock:
            if not self.live or self.claim is None:
                return
            now = self._clock()
            if now - self._last_good >= LOST_AFTER:
                self._end("the connection to the hub was lost")
                return
            if now < self._next_at:
                return
            before = self.resources
            asked = self.answer_by is not None
            try:
                reply = self._client.request("POST", f"/claims/{self.claim['id']}/renew")
                gone = tuple(r for r in before if r not in reply["claim"]["resources"])
                if gone and asked and all(needs_machines(r) for r in gone):
                    self.idle_released = True
                elif gone:
                    self.taken = gone
                self._adopt(reply)
            except HubError as exc:
                if not exc.transient:
                    self._end(exc.detail)
                    return
                self._failures += 1
                wait = (
                    RETRY_AFTER[self._failures - 1]
                    if self._failures <= len(RETRY_AFTER)
                    else self._every
                )
                self._next_at = now + wait
                LOGGER.warning("Claim renew failed (%s), retrying in %.0f s", exc.code, wait)
                if self.state != RENEW_FAILING:
                    self.state = RENEW_FAILING
                    self._on_change()

    def _run(self) -> None:
        while not self._stop.wait(TICK):
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                LOGGER.exception("Claim renew loop failed")

    # ── state ──────────────────────────────────────────────────────────────
    def _require_live(self) -> str:
        claim_id = self.claim_id
        if claim_id is None:
            raise HubError(0, "not_claimed", "You hold no claim.")
        return claim_id

    def _adopt(self, reply: dict[str, Any]) -> None:
        now = self._clock()
        self.claim = reply["claim"]
        self._tokens = dict(reply.get("claim_tokens") or {})
        self._every = float(reply.get("renew_every_seconds") or RENEW_EVERY)
        self._last_good, self._next_at, self._failures = now, now + self._every, 0
        self.state, self.end_reason = CLAIMED, ""
        self._on_change()

    def _end(self, reason: str) -> None:
        self.state, self.end_reason, self._tokens = ENDED, reason, {}
        LOGGER.info("Claim ended: %s", reason)
        self._on_change()

    def _clear(self) -> None:
        was = self.state
        self.state, self.claim, self.end_reason, self._tokens = NONE, None, "", {}
        if was != NONE:
            self._on_change()
