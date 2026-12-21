"""Hub maintenance commands. Run as the service user from the hub directory::

    .venv/bin/python manage.py key-create
    .venv/bin/python manage.py key-activate <kid>
    .venv/bin/python manage.py key-retire <kid>

Settings come from the same environment as the service (``/etc/lca-hub.env``).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from app.config import Settings
from app.keys import KeyStore, KeyStoreError


def main(argv: Sequence[str] | None = None, *, settings: Settings | None = None) -> int:
    parser = argparse.ArgumentParser(prog="manage.py", description="LCA Hub maintenance")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("key-create", help="publish a new signing key (not active yet)")
    activate = commands.add_parser(
        "key-activate", help="sign with a key published at least 24 h ago"
    )
    activate.add_argument("kid")
    retire = commands.add_parser("key-retire", help="stop publishing a key after 24 h")
    retire.add_argument("kid")
    args = parser.parse_args(argv)

    store = KeyStore((settings or Settings()).key_dir)
    try:
        if args.command == "key-create":
            kid = store.create_key()
            print(f"published {kid}; it may be activated after 24 h")
        elif args.command == "key-activate":
            store.activate(args.kid)
            print(f"{args.kid} is now the active signing key")
        elif args.command == "key-retire":
            store.retire(args.kid)
            print(f"{args.kid} retired; it leaves the JWKS in 24 h")
    except KeyStoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
