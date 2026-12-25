"""LCA Hub application (``uvicorn app.main:app``).

Routes, all under ``/hub`` (Apache forwards the prefix unchanged)::

    GET /hub/health                  liveness and the active key id
    GET /hub/.well-known/jwks.json   public signing keys (contract §3.1)
    GET /hub/channels                configured Twitch channels (contract §5.1)
    GET /hub/auth/start              begin Discord sign-in for LCA (contract §2.1)
    GET /hub/auth/discord/callback   Discord returns here
    POST /hub/auth/token             first token pair (contract §3.4)
    POST /hub/auth/refresh           rotate the refresh token, new pair
    POST /hub/auth/revoke            sign out one sign-in (family)
    GET /hub/me                      the signed-in user (access token)
    GET /hub/resources               who holds what (contract §6.2)
    GET /hub/resources/events        the same document as Server-Sent Events
    POST /hub/claims                 create a claim (contract §6.3)
    POST /hub/claims/{id}/renew      renew, fresh claim tokens (contract §6.4)
    POST /hub/claims/{id}/still-here the nodes are still needed (contract §6.4)
    PATCH /hub/claims/{id}           add or remove resources (contract §6.5)
    DELETE /hub/claims/{id}          release (contract §6.6)
    POST /hub/claims/{id}/force-release   admin only (contract §6.7)
    /hub/admin/*                     tiers, grants, guild roles, live claims (§4.3)
    /hub/owner/*                     testers on the test servers, superadmins only (§4.4)
    /hub/svc/*                       the same for the web panels (contract §8)

Nothing touches the filesystem until start-up (the lifespan), so importing this
module in tests is safe.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from logging.handlers import TimedRotatingFileHandler

import httpx
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from . import __version__, admin_api, audit, auth, claims_api, errors, owner_api, service_api
from .body_limit import BodyLimit
from .claims import ClaimStore
from .config import Settings
from .db import Database
from .directory import Directory
from .discord_api import DiscordClient
from .feed import ResourceFeed
from .gate import Gate
from .grants import GrantStore
from .keys import KeyStore
from .nodes import POLL_TIMEOUT, NodeList
from .power import HTTP_TIMEOUT, Power, answers, send_wake
from .ratelimit import RateLimiter
from .services import ServiceStore
from .testers import TesterStore
from .tiers import TierStore
from .tokens import TokenService

log = logging.getLogger("lca.hub")

AUDIT_PRUNE_INTERVAL = 24 * 60 * 60


def _setup_logging(log_dir: str) -> logging.Handler:
    os.makedirs(log_dir, exist_ok=True)
    handler = TimedRotatingFileHandler(
        os.path.join(log_dir, "hub.log"),
        when="midnight",
        backupCount=14,
        encoding="utf-8",
        utc=True,
    )
    formatter = logging.Formatter(
        "%(asctime)sZ %(levelname)s %(name)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S"
    )
    formatter.converter = time.gmtime  # UTC, like the audit log and key ids
    handler.setFormatter(formatter)
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    return handler


async def _prune_daily(audit_log: audit.AuditLog) -> None:
    while True:
        await asyncio.sleep(AUDIT_PRUNE_INTERVAL)
        try:
            audit_log.prune()
        except OSError:
            log.exception("audit prune failed")


def create_app(
    settings: Settings | None = None,
    *,
    clock: Callable[[], float] = time.time,
    discord_transport: httpx.BaseTransport | None = None,
    orchestrator_transport: httpx.BaseTransport | None = None,
    wake: Callable[[str], None] = send_wake,
    probe: Callable[[str], bool] = answers,
) -> FastAPI:
    """Build the app. The transports replace the network in tests."""
    settings = settings or Settings()
    keystore = KeyStore(settings.key_dir, clock=clock)
    audit_log = audit.AuditLog(settings.audit_dir, clock=clock)
    database = Database(settings.db_path)
    http = httpx.Client(timeout=5.0, transport=discord_transport)
    discord = DiscordClient(settings, http)
    tiers = TierStore(database, settings, clock)
    testers = TesterStore(database, settings, clock)
    grants = GrantStore(database, settings, clock)
    gate = Gate(discord, tiers, testers, grants, clock)
    directory = Directory(discord, clock)
    tokens = TokenService(keystore, database, settings, clock)
    claim_store = ClaimStore(database, settings, audit_log, clock)
    services = ServiceStore(database, clock)
    feed = ResourceFeed(claim_store.resources_doc)
    # On the LAN: never through a proxy from the environment.
    orchestrator_http = httpx.Client(
        timeout=POLL_TIMEOUT, transport=orchestrator_transport, trust_env=False
    )
    power_http = httpx.Client(
        timeout=HTTP_TIMEOUT, transport=orchestrator_transport, trust_env=False
    )
    power = Power(
        database, settings, claim_store, audit_log, power_http, clock, feed.poke,
        wake=wake, probe=probe,
    )  # fmt: skip
    claim_store.power_doc = power.doc

    def claims_changed() -> None:
        feed.poke()
        power.poke()

    claim_store.on_change = claims_changed
    nodes = NodeList(database, settings, orchestrator_http, clock, feed.poke, power.box_may_be_off)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        handler = _setup_logging(settings.log_dir)
        try:
            database.open()
            audit.configure(audit_log)
            try:
                kid = keystore.ensure_initial_key()
            except OSError:
                log.exception("could not create or load the signing key")
                kid = None
            if kid is None:
                log.error("no active signing key; /hub/health answers 503")
            try:
                audit_log.prune()
            except OSError:
                log.exception("audit prune failed")
            pruner = asyncio.create_task(_prune_daily(audit_log))
            feeder = asyncio.create_task(feed.run())
            node_poller = asyncio.create_task(nodes.run())
            power_task = asyncio.create_task(power.run())
            log.info("hub %s started", __version__)
            try:
                yield
            finally:
                # Let the feed finish its current refresh before the database closes.
                feed.stop()
                power.stop()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(power_task), timeout=2)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(feeder), timeout=5)
                for task in (pruner, node_poller, power_task, feeder):
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
        finally:
            database.close()
            http.close()
            orchestrator_http.close()
            power_http.close()
            log.removeHandler(handler)
            handler.close()

    app = FastAPI(
        title="LCA Hub",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.keys = keystore
    app.state.audit = audit_log
    app.state.db = database
    app.state.tiers = tiers
    app.state.testers = testers
    app.state.grants = grants
    app.state.gate = gate
    app.state.tokens = tokens
    app.state.claims = claim_store
    app.state.feed = feed
    app.state.nodes = nodes
    app.state.power = power
    app.state.services = services
    errors.install(app)
    app.add_middleware(BodyLimit)

    router = APIRouter(prefix="/hub")

    @router.get("/health")
    def health(request: Request) -> JSONResponse:
        kid = request.app.state.keys.active_kid()
        if kid is None:
            return errors.error_response(
                503, "no_signing_key", "The hub has no active signing key."
            )
        return JSONResponse({"ok": True, "version": __version__, "active_kid": kid})

    @router.get("/.well-known/jwks.json")
    def jwks(request: Request) -> JSONResponse:
        key_set = request.app.state.keys.jwks()
        if not key_set["keys"]:
            return errors.error_response(
                503,
                "no_signing_key",
                "The hub has no published signing key.",
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(key_set, headers={"Cache-Control": "max-age=300"})

    @router.get("/channels")
    def channels(request: Request) -> JSONResponse:
        return JSONResponse({"channels": list(request.app.state.settings.channels)})

    app.include_router(router)
    app.include_router(
        auth.build_router(
            settings=settings,
            db=database,
            discord=discord,
            gate=gate,
            directory=directory,
            tokens=tokens,
            audit_log=audit_log,
            limiter=RateLimiter(10, 60.0, clock),
            clock=clock,
        )
    )
    app.include_router(
        claims_api.build_router(
            store=claim_store,
            testers=testers,
            gate=gate,
            tokens=tokens,
            feed=feed,
            limiter=RateLimiter(60, 60.0, clock),
            clock=clock,
        )
    )
    app.include_router(
        admin_api.build_router(
            settings=settings,
            tiers=tiers,
            grants=grants,
            claims=claim_store,
            gate=gate,
            tokens=tokens,
            directory=directory,
            audit_log=audit_log,
        )
    )
    app.include_router(
        owner_api.build_router(
            settings=settings,
            testers=testers,
            claims=claim_store,
            power=power,
            tokens=tokens,
            directory=directory,
            audit_log=audit_log,
        )
    )
    app.include_router(
        service_api.build_router(
            settings=settings,
            store=claim_store,
            services=services,
            gate=gate,
            directory=directory,
            feed=feed,
            audit_log=audit_log,
            limiter=RateLimiter(600, 60.0, clock),
            clock=clock,
        )
    )
    return app


app = create_app()
