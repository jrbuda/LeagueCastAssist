# lca telestrator relay

Serves the shared drawing room at **https://lca.budaslounge.com/telestrator** — the same
room the desktop app can host locally, just reachable by commentators anywhere.

```
GET /telestrator            -> overlay page (redirect-style proxy to /overlay)
GET /telestrator/overlay    -> transparent page for an OBS Browser Source
GET /telestrator/control    -> producer page: commentators, hide, clear
GET /telestrator/health     -> {"ok": true, "rooms": n, "casters": [...], ...}
WS  /telestrator/ws         -> ?role=caster|viewer|control&id=<name>&room=<code>&person=<id>
                               control also sends as=caster|producer; a viewer needs no person
```

The relay is **multi-room**: any 3–32 character code (`a-z 0-9 - _`) opens its own room, and two people
who type the same code meet. There is no fixed room code on the server and nothing to register -- whoever
hosts the cast picks the code and tells the commentators.

Host `bots@192.168.1.9` (`webserver`), running as `aihelper`. Apache proxies
`/telestrator` to loopback `127.0.0.1:38031`; Cloudflare terminates TLS in front of it.
No new DNS record and no new certificate: it lives under the existing `lca` host.

## Layout on the server

```
/home/aihelper/telestrator/
  app/league_cast_assist/telestrator/   the module, copied verbatim from src/ in this repo
  venv/                                 python3.10 venv with aiohttp only
  telestrator.env                       LCA_TELESTRATOR_HOST/PORT (mode 600)
  lca-telestrator.service               copy of this repo's server/telestrator/*.service
  apache-telestrator.conf               the snippet that went into lca.conf, for reference
```

The relay is deliberately the *same code* the desktop app embeds, so there is one
protocol and one set of tests. Copying it wholesale (see below) is what keeps it in sync.

## Update the code

From the repo root:

```powershell
python -m pytest tests/test_telestrator.py            # green before you ship it
$stage = ".tmp/telestrator-deploy"
Remove-Item -Recurse -Force $stage -ErrorAction SilentlyContinue
New-Item -ItemType Directory "$stage/league_cast_assist" -Force | Out-Null
Copy-Item "src/league_cast_assist/__init__.py" "$stage/league_cast_assist/"
Copy-Item "src/league_cast_assist/telestrator" "$stage/league_cast_assist/telestrator" -Recurse
Get-ChildItem $stage -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force
scp -r "$stage/league_cast_assist" aihelper@192.168.1.9:/home/aihelper/telestrator/app/
```

Then `sudo systemctl restart lca-telestrator`. The pages are served from the same
folder, so an HTML change only needs the restart, not a new deploy path.

## Day-to-day

| Task | Command |
|---|---|
| Status | `systemctl status lca-telestrator --no-pager` |
| Logs | `journalctl -u lca-telestrator -f` |
| Restart after a code/page change | `sudo systemctl restart lca-telestrator` |
| See who is in which room | `curl -s https://lca.budaslounge.com/telestrator/health` |
| Smoke test | `curl -s https://lca.budaslounge.com/telestrator/health` |

## Room codes and what protects them

There is no server-side room list and no key to provision: a room code *is* the room, and an optional
per-room password is set by whoever opens it first. Treat the pair like a meeting ID and passcode.
"Generate a code" in LCA makes one that cannot be guessed (`ember-k7fq-x9tm`); a short one typed by hand can.
A caster whom the producer removes is refused until they press Start drawing again.
`/health` reports counts only -- never codes, passwords or display names -- so nothing on the server
advertises a room to be scanned. The blast radius of a guessed code is bounded by design:

| Limit | Value |
|---|---|
| Live rooms | 64 (an empty room is released after 1 h without drawing input) |
| Commentators per room | 16 |
| Viewers per room | 64 |
| Connections per IP | 12 |
| Different codes and passwords tried per IP (an IPv6 /64 counts as one) | 10 in 10 minutes; the same one again is free |
| Messages per connection | 120/s, then the socket is closed (4008) |
| Room code | 3–32 chars; capitalisation folded, nothing else rewritten |
| Room password | optional, ≤64 chars, stored as a sha256 digest in memory only |
| Display name | 1–32 chars; blank gets `casterN`; a held name is a 409, never a takeover |
| Stroke payload | 2 MB message, 500 strokes, 100k points |
| Match shared by the producer | one per room, at most twice a second; text loses `<` and `>`, 20 players, 20k values; memory only |

Cross-origin WebSocket handshakes are refused (an `Origin` that does not match the Host is a 403), so a
web page on another site cannot reach a loopback relay a producer is running on their own machine.

## Why WebSockets need their own Apache rule

`ProxyPass /telestrator/ws ws://127.0.0.1:38031/ws` uses `mod_proxy_wstunnel`; the plain
`ProxyPass /telestrator/ http://127.0.0.1:38031/` handles the three HTML/JSON routes.
Both must sit **above** the existing `ProxyPass / http://127.0.0.1:38030/` line in
`lca.conf`, otherwise the music service wins and `/telestrator` 404s. The trailing slash
on the http rule is what strips the prefix; without it the backend receives `//health`.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `/telestrator/health` returns `404: Not Found` with 14 bytes | the proxy forwarded `/telestrator/health` verbatim; the source rule needs the trailing slash (`/telestrator/`) |
| `/telestrator/*` returns the music service's 404 JSON | the telestrator rules ended up *after* `ProxyPass /`; move them above it and reload |
| WebSocket connects then immediately closes | `mod_proxy_wstunnel` not enabled (`a2enmod proxy_wstunnel`, reload) |
| App says "reconnecting…" forever | the code did not survive normalisation (3–32 chars, letters/digits/-/_), or the relay is down |
| A commentator is alone in the room | one side has a typo or an extra character; compare the code and password on both machines (the relay does not expose room lists) |
| Commentators appear then vanish | by design: after the 90-second reconnect window the relay clears that commentator's layer so a stale drawing cannot sit on air |
| A browser connects but the page reports 403 | the page is served from a different host than the relay (cross-origin guard); use the URL the relay printed, or the `/telestrator` route |
| The overlay says "that display name is already in this room" | somebody is already using it; type a different name (a blank name is auto-numbered) |
| The room suddenly needs a password it did not before | the first connection after the room was released created it again; reopen it from the app that knows the password |
