"""Hub maintenance commands. Run as the service user from the hub directory::

    .venv/bin/python manage.py key-create
    .venv/bin/python manage.py key-activate <kid>
    .venv/bin/python manage.py key-retire <kid>
    .venv/bin/python manage.py tier-set --role <id> <tier>
    .venv/bin/python manage.py tier-set --user <id> <tier>
    .venv/bin/python manage.py tier-clear --role <id>
    .venv/bin/python manage.py tier-clear --user <id>
    .venv/bin/python manage.py tier-list
    .venv/bin/python manage.py grant-set --role <id> <scope> [<scope>]
    .venv/bin/python manage.py grant-set --user <id> <scope> [<scope>]
    .venv/bin/python manage.py grant-clear --role <id>
    .venv/bin/python manage.py grant-clear --user <id>
    .venv/bin/python manage.py import-voicebots-permissions <permissions.json> --guild <id>
    .venv/bin/python manage.py service-create <id>
    .venv/bin/python manage.py service-disable <id>
    .venv/bin/python manage.py backup [<folder>] [--keep <days>]

Settings come from the same environment as the service (``/etc/lca-hub.env``).
"""

from __future__ import annotations

import argparse
import getpass
import os
import sqlite3
import sys
import time
from collections.abc import Callable, Sequence

from app.audit import AuditLog
from app.backup import BackupError, back_up
from app.config import Settings
from app.db import Database
from app.grants import GrantStore, describe, in_order
from app.keys import KeyStore, KeyStoreError
from app.permissions import GRANTABLE_SCOPES, TIERS
from app.services import SERVICE_IDS, ServiceError, ServiceStore
from app.tiers import TierStore
from app.voicebots_import import GrantsError, read_grants


class SettingsError(Exception):
    """The environment lacks a setting this command needs."""


def _discord_id(value: str) -> str:
    if not (value.isdigit() and 15 <= len(value) <= 21):
        raise argparse.ArgumentTypeError(f"{value!r} is not a Discord id")
    return value


def _days(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number of days")
    return int(value)


def _target(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--role", type=_discord_id, help="Discord role id")
    group.add_argument("--user", type=_discord_id, help="Discord user id")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="manage.py", description="LCA Hub maintenance")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("key-create", help="publish a new signing key (not active yet)")
    activate = commands.add_parser(
        "key-activate", help="sign with a key published at least 24 h ago"
    )
    activate.add_argument("kid")
    retire = commands.add_parser("key-retire", help="stop publishing a key after 24 h")
    retire.add_argument("kid")
    tier_set = commands.add_parser("tier-set", help="map a role or user to a tier")
    _target(tier_set)
    tier_set.add_argument("tier", choices=TIERS)
    tier_clear = commands.add_parser("tier-clear", help="remove a role or user mapping")
    _target(tier_clear)
    commands.add_parser("tier-list", help="show role and user mappings, grants and superadmins")
    grant_set = commands.add_parser(
        "grant-set", help="give a producer role or user these scopes, and no other grant"
    )
    _target(grant_set)
    grant_set.add_argument("scopes", nargs="+", choices=GRANTABLE_SCOPES)
    grant_clear = commands.add_parser("grant-clear", help="remove a role's or user's grants")
    _target(grant_clear)
    importer = commands.add_parser(
        "import-voicebots-permissions", help="copy one guild's grants from the VoiceBots panel"
    )
    importer.add_argument("path", help="the panel's permissions.json")
    importer.add_argument("--guild", type=_discord_id, required=True, help="Discord server id")
    importer.add_argument("--dry-run", action="store_true", help="print without writing")
    importer.add_argument("--overwrite", action="store_true", help="replace existing rows")
    service_create = commands.add_parser(
        "service-create", help="create a web panel's credential and print its secret once"
    )
    service_create.add_argument("id", choices=SERVICE_IDS)
    service_disable = commands.add_parser(
        "service-disable", help="refuse a web panel's credential from now on"
    )
    service_disable.add_argument("id", choices=SERVICE_IDS)
    backup = commands.add_parser("backup", help="copy the database while the hub runs")
    backup.add_argument("folder", nargs="?", help="default: backups, next to the database")
    backup.add_argument("--keep", type=_days, default=14, help="how many days to keep (14)")
    return parser


def _keys(store: KeyStore, args: argparse.Namespace) -> None:
    if args.command == "key-create":
        kid = store.create_key()
        print(f"published {kid}; it may be activated after 24 h")
    elif args.command == "key-activate":
        store.activate(args.kid)
        print(f"{args.kid} is now the active signing key")
    elif args.command == "key-retire":
        store.retire(args.kid)
        print(f"{args.kid} retired; it leaves the JWKS in 24 h")


def _audit(
    settings: Settings,
    clock: Callable[[], float],
    action: str,
    target: str,
    detail: str = "",
    server: str = "",
) -> None:
    AuditLog(settings.audit_dir, clock=clock).write(
        actor_id="",
        actor_name=getpass.getuser(),
        via="cli",
        claim_id="",
        server=server,
        channel="",
        action=action,
        target=target,
        result="ok",
        detail=detail,
    )


def _services(settings: Settings, args: argparse.Namespace, clock: Callable[[], float]) -> None:
    db = Database(settings.db_path)
    db.open()
    try:
        store = ServiceStore(db, clock)
        if args.command == "service-create":
            secret = store.create(args.id)
            _audit(settings, clock, "service.create", args.id)
            print(f"{args.id} secret, shown only once; put it in that service's env file:")
            print(secret)
        else:
            store.disable(args.id)
            _audit(settings, clock, "service.disable", args.id)
            print(f"{args.id} disabled")
    finally:
        db.close()


def _import(settings: Settings, args: argparse.Namespace, clock: Callable[[], float]) -> None:
    grants = read_grants(args.path, args.guild)
    if settings.discord_guild_id and settings.discord_guild_id != args.guild:
        grants.warnings.append(
            f"tiers count only on {settings.discord_guild_id}, the hub's own server; "
            f"these are stored for {args.guild} and give no access"
        )
    db = Database(settings.db_path)
    db.open()
    try:
        store = TierStore(db, settings, clock, guild_id=args.guild)
        listing = store.list()
        existing = {("role", r["id"]): r["tier"] for r in listing["roles"]}
        existing |= {("user", u["id"]): u["tier"] for u in listing["users"]}
        written = 0
        for kind, key, tier in grants.rows:
            old = existing.get((kind, key))
            if kind == "user" and key in settings.superadmins:
                print(f"{kind} {key}: skipped, a superadmin is always admin")
            elif old == tier:
                print(f"{kind} {key}: already {tier}")
            elif old is not None and not args.overwrite:
                print(f"{kind} {key}: kept {old} (the panel has {tier}; --overwrite replaces it)")
            else:
                detail = f"{old or 'unset'} -> {tier}"
                if not args.dry_run:
                    (store.set_role if kind == "role" else store.set_user)(key, tier)
                    _audit(
                        settings,
                        clock,
                        "permissions.change",
                        f"{kind}:{key}",
                        detail,
                        args.guild,
                    )
                print(f"{kind} {key}: {detail}")
                written += 1
        for warning in grants.warnings:
            print(f"warning: {warning}")
        print(f"{written} {'would be written (dry run)' if args.dry_run else 'written'}")
    finally:
        db.close()


def _tiers(settings: Settings, args: argparse.Namespace, clock: Callable[[], float]) -> None:
    if not settings.discord_guild_id:
        raise SettingsError("HUB_DISCORD_GUILD_ID is not set; tiers belong to one Discord server")
    db = Database(settings.db_path)
    db.open()
    try:
        store = TierStore(db, settings, clock)
        grants = GrantStore(db, settings, clock)
        if args.command == "tier-list":
            listing = store.list()
            print(f"guild {store.guild_id}")
            for row in listing["roles"]:
                print(f"role {row['id']}: {row['tier']}")
            for row in listing["users"]:
                print(f"user {row['id']}: {row['tier']}")
            for grant_kind in ("role", "user"):
                for target, scopes in grants.list(grant_kind):
                    print(f"grant {grant_kind} {target}: {', '.join(scopes)}")
            for user_id in settings.superadmins:
                print(f"superadmin {user_id}: admin")
            return
        kind, key = ("role", args.role) if args.role else ("user", args.user)
        if args.command.startswith("grant-"):
            scopes = in_order(args.scopes if args.command == "grant-set" else ())
            detail = describe(grants.set(kind, key, scopes), scopes)
        elif args.command == "tier-set":
            setter = store.set_role if kind == "role" else store.set_user
            old = setter(key, args.tier)
            detail = f"{old or 'unset'} -> {args.tier}"
        else:
            clearer = store.clear_role if kind == "role" else store.clear_user
            old = clearer(key)
            detail = f"{old or 'unset'} -> unset"
        _audit(
            settings,
            clock,
            "permissions.change",
            f"{kind}:{key}",
            detail,
            store.guild_id,
        )
        print(f"{kind} {key}: {detail}")
    finally:
        db.close()


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    clock: Callable[[], float] = time.time,
) -> int:
    args = _parser().parse_args(argv)
    settings = settings or Settings()
    try:
        if args.command.startswith("key-"):
            _keys(KeyStore(settings.key_dir, clock=clock), args)
        elif args.command.startswith("service-"):
            _services(settings, args, clock)
        elif args.command == "backup":
            folder = args.folder or os.path.join(os.path.dirname(settings.db_path), "backups")
            print(f"saved {back_up(settings.db_path, folder, args.keep, clock())}")
        elif args.command == "import-voicebots-permissions":
            _import(settings, args, clock)
        else:
            _tiers(settings, args, clock)
    except (
        BackupError, GrantsError, KeyStoreError, OSError, ServiceError, SettingsError, sqlite3.Error
    ) as exc:  # fmt: skip
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
