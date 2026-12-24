# LCA Hub

Signs producers in with Discord, decides what they may do, and holds the claims. LCA, the VoiceBots panel,
the overlay relay and LeagueStream all follow it. The rules between them are in the
[contract](../../docs/integration/CONTRACT.md); this page is about running the hub.

FastAPI and SQLite, one process, `127.0.0.1:38060`, public at `https://lca.budaslounge.com/hub/`.

## Where things are

| What | Where |
|---|---|
| Program | `/home/bots/LeagueCastAssistServer/hub`, with its own `.venv` |
| Service | `lca-hub.service`, runs as `bots` |
| Settings and secrets | `/etc/lca-hub.env` (root:bots, 640). Every setting is in [`hub.env.example`](deploy/hub.env.example) |
| Database: tiers, grants, testers, claims | `/var/lib/lca-hub/hub.db` |
| Signing keys | `/var/lib/lca-hub/keys` |
| Audit log | `/var/log/lca-hub/audit` |

## Install

1. Copy `app/`, `manage.py` and `requirements.txt` to the program folder. Create `.venv` there and install
   `requirements.txt`.
2. Create the settings file from `deploy/hub.env.example`, and the data and log folders, owned by `bots`.
3. Install `deploy/lca-hub.service`.
4. Add `deploy/apache-hub.conf` to the web server's site, **before** its catch-all `ProxyPass /`.
5. Create the first signing key (below), then start the service.

**Only Cloudflare may reach the web server.** The hub limits sign-in attempts by the address Cloudflare
reports (`CF-Connecting-IP`). Whoever reaches the web server directly could make that address up. Limit
the firewall to Cloudflare's addresses, or use a Cloudflare Tunnel.

## Update

Replace `app/` and `manage.py`, install `requirements.txt` again, and restart `lca-hub`. It is back within
seconds, and LCA reconnects by itself. Claims are in the database and live on for 90 seconds without a
renewal.

## Discord

- One Discord application with a bot. Redirect: `https://lca.budaslounge.com/hub/auth/discord/callback`.
- The bot must be in every server below. It reads roles and members; it needs no rights to write.
- `HUB_DISCORD_GUILD_ID` is The Archives, the only production server.
- `HUB_TEST_GUILDS` are the test servers. Nobody sees them except superadmins and the testers they add.
- `HUB_SUPERADMINS` always have every right, whatever the database says. That is the way back in after a
  mistake with the tiers.

## Commands

Run them as `bots` in the program folder, with the settings loaded:

```bash
set -a; . /etc/lca-hub.env; set +a
.venv/bin/python manage.py <command>
```

| Command | What it does |
|---|---|
| `tier-list` | shows all tiers, grants and superadmins |
| `tier-set --role <id> producer` | gives a Discord role a tier; `--user <id>` for one person |
| `tier-clear --role <id>` | removes it |
| `grant-set --role <id> leaguestream:solo` | allows autostreams; it replaces the role's other grants |
| `grant-clear --role <id>` | removes the grants |
| `service-create <service>` | makes the credential of a web panel and shows its secret **once** |
| `service-disable <service>` | refuses that credential from now on |
| `key-create`, `key-activate <key>`, `key-retire <key>` | signing keys, see below |
| `import-voicebots-permissions <file> --guild <id>` | the one-time copy of the old VoiceBots permissions |

Tiers, grants and testers are easier to change in LCA, on the Admin tab.

## Signing keys

Every service checks tokens with the hub's public keys, so a change needs an overlap:

1. `key-create` publishes a new key. Wait at least 24 hours; `key-activate` refuses to go sooner.
2. `key-activate <key>` signs with it from now on.
3. `key-retire <old key>` stops publishing the old one after another 24 hours.

## Switching machines on and off

`HUB_POWER_MODE` decides whether the hub starts and stops the nodes and the stream server by the claims:
`off`, `watch` (only writes to the audit log what it would do) or `on`. See section 11.6 of the contract.

## Backup

There is no automatic backup yet. Copy the database while the hub runs with SQLite's own copy, never with
`cp`:

```bash
.venv/bin/python -c "import os,sqlite3; a=sqlite3.connect('/var/lib/lca-hub/hub.db'); b=sqlite3.connect(os.path.expanduser('~/hub-backup.db')); a.backup(b); b.close()"
```

Without the signing keys everybody only has to sign in again. Treat a copy of them like a password.

## Tests

```bash
python -m pip install -r server/hub/requirements-dev.txt
ruff check server/hub
python -m pytest server/hub/tests
```
