# LCA integration contract

**Status:** agreed (LeagueCastAssist#8). **Version:** 1.10.0.

This document is the single source of truth for how LeagueCastAssist (LCA), the LCA Hub,
VoiceBots, the overlay relay and LeagueStream work together. Every integration issue is
implemented against it. Code that disagrees with this document is wrong, even if it works.

**Change rule.** An implementation PR may not change behaviour described here. If an issue
cannot be done as written, the PR stops and the question goes back to the maintainers. A
contract change is its own PR to this file, reviewed by the maintainers, and bumps the
version.

---

## 1. Parties

| Party | Repo | Runs at | Role in this contract |
|---|---|---|---|
| **Hub** | `jrbuda/LeagueCastAssist`, `server/hub/` | `https://lca.budaslounge.com/hub/` on `192.168.1.9` | Identity, permissions, claims, token signing, audit |
| **LCA** | `jrbuda/LeagueCastAssist`, `src/` | Producer's Windows PC | Signs in, claims, calls services as the producer |
| **VoiceBots panel** | `jrbuda/VoiceBotsTA`, `panel/` | `https://voicebots.budaslounge.com/` | Runs the voice relays |
| **Overlay relay** | `jrbuda/TATwitchHoverExtension`, `relay/` | `https://overlay.budaslounge.com/` | Receives rosters, serves the Twitch extension |
| **LeagueStream portal** | `jrbuda/LeagueStream`, `portal/` | `https://lca.budaslounge.com/producer/` | Producer API in front of the orchestrator |
| **LeagueStream orchestrator** | `jrbuda/LeagueStream`, `orchestrator/` | `http://192.168.1.20:8080` (LAN only) | Nodes, sessions, stitching, sending to Twitch. Never called by LCA directly |
| **POV nodes** | `jrbuda/LeagueStream`, `agent/` | `192.168.1.31`, `.32`, `.33` (LAN only) | Spectate and publish. Called only by the orchestrator |
| **Media server** | `jrbuda/LeagueCastAssist`, `server/lca_server.py` | `https://lca.budaslounge.com/` | Music catalog and files |

Service names used in tokens (`aud`) and in this document:
`hub`, `voicebots`, `overlay`, `leaguestream`, `media`.

LCA is where producers control everything. The work itself never depends on a producer's PC
or a developer's PC: LeagueStream sessions run on `192.168.1.20` and the nodes, and keep
running when LCA closes. The one thing that comes from the producer's PC is its spectator
clock (§11.3).

All traffic that leaves the LAN is HTTPS, and no party accepts a hub token over plain HTTP.
The only plain-HTTP calls are LAN-internal server-to-server calls that already exist (portal
and hub → orchestrator on `192.168.1.20`, orchestrator → nodes); no hub token travels on
them. No token ever appears in a URL, a query string, a log line, an error message or a crash
report.

---

## 2. Identity: Discord sign-in

The hub is the only party that talks to Discord for sign-in. Other services never see a
Discord access token.

### 2.1 Desktop flow (LCA): authorization code + PKCE + loopback

1. LCA generates `code_verifier` (43–128 chars, RFC 7636) and `code_challenge = BASE64URL(SHA256(verifier))`,
   and a random `state` (32 bytes, base64url).
2. LCA opens a listener on `127.0.0.1:<random free port>` that accepts **exactly one** request
   to path `/callback`, then closes.
3. LCA opens the browser at:
   `GET /hub/auth/start?redirect_port=<port>&code_challenge=<c>&code_challenge_method=S256&state=<state>`
4. The hub redirects the browser to Discord (scope `identify` only), with its own server-side
   state that remembers the LCA port, challenge and state. The user's Discord token is used
   once to read their id and name, then discarded.
5. Discord returns to `/hub/auth/discord/callback`. The hub checks the gate (§2.3). On success
   it creates a one-time **auth code** (32 bytes, valid 60 s, single use) and redirects the
   browser to `http://127.0.0.1:<port>/callback?code=<auth code>&state=<state>`.
   On failure it shows an error page and does **not** redirect to LCA.
6. LCA checks `state` matches, then calls `POST /hub/auth/token`
   `{"grant_type":"authorization_code","code":"…","code_verifier":"…"}`.
7. The hub returns the token pair (§3.4).

The redirect target is always `http://127.0.0.1:<port>/callback`. The hub refuses any other
host, scheme or path, and refuses ports outside 1024–65535.

### 2.2 Web panels: sign-in stays where it is

The VoiceBots panel and LeagueStream portal keep their own Discord login for browser users.
For permissions and claims they ask the hub on the user's behalf (§8).

### 2.3 The gate

A user may sign in only if they have access to at least one Discord server:

- **The Archives** (`HUB_DISCORD_GUILD_ID`): a member who resolves to a tier other than `none`
  under §4.3; or
- **a test server** (§4.4): a member whom a superadmin has made a tester there.

Membership and roles are read by the hub's own Discord bot (`HUB_DISCORD_BOT_TOKEN`, the bot
of the hub's Discord application, added to each server with no permissions) with
`GET /guilds/{guild}/members/{user}`. `404` means not a member. Results are cached for 60 s.
When Discord does not answer, a refresh (§3.4), a renew (§6.4) and the service API's user lookup
(§8) use the last successful lookup for up to one hour, so an outage at Discord does not end a
running show. A new sign-in or claim never does. Tiers, grants and testers are the hub's own data
and count at once.

Refusals show a page naming the reason (`not a member of The Archives`,
`no LCA access for your roles`); they never mention test servers. The gate is re-evaluated on
every refresh (§3.4); a user who loses the role loses access at their next refresh.

Every session acts on **one server at a time**: The Archives if the user has access there,
else their first test server. Only a user with access to more than one can switch (§3.4).

---

## 3. Tokens

### 3.1 Algorithm and keys

- JWT, `alg: EdDSA` (Ed25519), `typ: JWT`, header `kid` set.
- Public keys at `GET /hub/.well-known/jwks.json` (no auth, `Cache-Control: max-age=300`).
- Private keys live only on the hub host, file mode 600, never committed.
- **Rotation:** a new key is published in the JWKS at least 24 h before the hub signs with it;
  the old key stays published for 24 h after the hub stops signing with it.
- Verifiers cache the JWKS for 5 minutes and refetch once immediately when they meet an
  unknown `kid`. They never fetch more than once per 10 s.
- Verifiers allow **30 s** of clock skew on `exp` and `nbf`, no more.

### 3.2 Access token

Proves who the user is and what they may do. Used for the hub API and for **read-only**
routes on services.

```json
{
  "iss": "https://lca.budaslounge.com/hub",
  "sub": "123456789012345678",
  "name": "BigBuda",
  "aud": ["hub", "voicebots", "overlay", "leaguestream", "media"],
  "server": "1439433626721976454",
  "tier": "producer",
  "scopes": ["voicebots:view", "voicebots:start", "…"],
  "iat": 1797800000, "nbf": 1797800000, "exp": 1797800600,
  "jti": "base64url 16 bytes",
  "typ": "access"
}
```

- `sub` is the Discord user id as a string.
- Lifetime **10 minutes**.
- `server` is the Discord server this token acts on. `tier` and `scopes` are the user's on
  **that server only**, from §4, at the moment of issue.

### 3.3 Claim token

Proves the caller holds a claim on specific resources. **Required for every state-changing
action** on a service. One claim token per service that the claim touches.

```json
{
  "iss": "https://lca.budaslounge.com/hub",
  "sub": "123456789012345678",
  "name": "BigBuda",
  "aud": "voicebots",
  "claim_id": "clm_base64url16",
  "server": "1439433626721976454",
  "channel": "thearchiveslol",
  "resources": ["voicebots"],
  "scopes": ["voicebots:start", "voicebots:stop", "…"],
  "iat": 1797800000, "nbf": 1797800000, "exp": 1797800060,
  "jti": "base64url 16 bytes",
  "typ": "claim"
}
```

- `aud` is a single service name.
- `resources` holds only the claimed resources that belong to that service (§5.2).
- `scopes` holds only that service's scopes.
- Lifetime **60 seconds**. LCA gets fresh ones every 30 s from the renew call (§6.4).

### 3.4 Refresh token and the token pair

`POST /hub/auth/token` and `POST /hub/auth/refresh` return:

```json
{
  "access_token": "…", "access_expires_at": 1797800600,
  "refresh_token": "rt_…", "refresh_expires_at": 1799009600,
  "user": {"id": "1234…", "name": "BigBuda", "server": "1439…", "tier": "producer",
           "scopes": ["…"], "servers": [{"id": "1439…", "name": "The Archives"}]}
}
```

- `servers` lists every server this user has access to, The Archives first. LCA shows a server
  choice only when there is more than one, so nobody else learns that test servers exist.

- Refresh token: opaque, 32 random bytes, base64url, prefix `rt_`. Stored by the hub as
  SHA-256 only. Lifetime **14 days**. **Rotated on every use**: the old one is dead.
- **Reuse detection:** presenting an already-rotated refresh token revokes every refresh
  token in that sign-in (the "family") and records `token.reuse_detected` in the audit log.
- **Lost answer:** for 60 s after its rotation, a token is accepted once more if the token that
  replaced it was never used. The unused one is dead from then on, and presenting it is reuse.
  Otherwise one dropped connection during a show would sign the producer out.
- `POST /hub/auth/refresh` `{"refresh_token":"rt_…","server":"1439…"}`. Re-runs the gate
  (§2.3). `server` is optional and is how a user switches; without it the default server
  applies. A server the user has no access to → `403 not_permitted`, and the refresh token
  stays valid. LCA releases its claims before it switches.
- `POST /hub/auth/revoke` `{"refresh_token":"rt_…"}` signs out that family. Always `200`.
- LCA refreshes the access token when it has less than 120 s left.
- LCA stores the refresh token **only** in Windows Credential Manager (Python `keyring`,
  service name `LeagueCastAssist Hub`, user name = Discord id). Access and claim tokens live
  in memory only.

### 3.5 How a service verifies a token (all services, same steps)

1. Read `Authorization: Bearer <jwt>`. Missing → `401 token_missing`.
2. Verify signature against the JWKS by `kid`, `iss` exact match, `nbf`/`exp` with 30 s skew.
   Any failure → `401 token_invalid`.
3. `aud` must include (access) or equal (claim) the service's own name → else `401 token_invalid`.
4. For a read-only route: `typ` may be `access` or `claim`; the route's read scope
   (`<service>:view`, or `media:read` on the media server) must be present → else
   `403 not_permitted`.
5. For a state-changing route: `typ` must be `claim` → else `403 claim_required`.
   The route's resource must be in `resources` → else `409 not_claimed`.
   The route's scope must be in `scopes` → else `403 not_permitted`.
   VoiceBots acts on the token's `server`, on read-only routes too. A request that names a
   different Discord server → `403 not_permitted`.
6. Record the action in the service's audit log (§10) with `sub`, `name`, `claim_id`.

Services do **not** call the hub per request. They only fetch the JWKS (§3.1) and, for web
panels, use the service API (§8).

---

## 4. Permissions (decided by the hub)

The hub alone decides who may do what. Services enforce the scopes in the token and do not
keep their own permission tables for hub-authenticated callers. The VoiceBots permission
board moves into the hub (§11.1).

### 4.1 Scopes

| Scope | Allows |
|---|---|
| `hub:claim` | Create, renew and release own claims |
| `hub:admin` | Admin API (§4.3), force-release any claim. For every change the hub also checks that the user is an admin now; the token may be 10 minutes old |
| `voicebots:view` | Status, channel list, speakers |
| `voicebots:start` / `voicebots:stop` | Start / stop relays (one or all) |
| `voicebots:mute` | Mute / unmute |
| `voicebots:delay` | Delay, clocks, clear clocks |
| `voicebots:reset` | Discard buffered audio |
| `voicebots:channels` | Choose team / output channels, AGC |
| `voicebots:admin` | Logs, delay split, silence timeout (web panel only) |
| `overlay:view` | Read channel health |
| `overlay:publish` | Publish rosters |
| `leaguestream:view` | Nodes, matches, restream health, events |
| `leaguestream:solo` | Autostream start / stop |
| `leaguestream:pov` | Friend requests, attach nodes, three-lane view start / stop |
| `leaguestream:replay` | Instant replays (a stub for now, §11.3) |
| `media:read` | Music manifest and files |

### 4.2 Tiers

| Tier | Scopes |
|---|---|
| `none` | none (cannot sign in) |
| `viewer` | every `:view` scope, `media:read` |
| `producer` | everything except `hub:admin`, `voicebots:admin`, `leaguestream:solo` and `leaguestream:replay` |
| `admin` | everything |

### 4.3 Mapping users to tiers

Stored in the hub database. Edited through the hub admin API (`hub:admin` only), which the
LCA Admin page uses, or with `server/hub/manage.py` on the server:

- `GET /hub/admin/tiers` → `{"roles": [{"id","name","tier"}], "users": [{"id","name","tier"}], "superadmins": ["…"]}`
- `PUT /hub/admin/tiers/roles/{role_id}` / `PUT /hub/admin/tiers/users/{user_id}` with `{"tier": "viewer"}`
- `DELETE /hub/admin/tiers/roles/{role_id}` / `DELETE /hub/admin/tiers/users/{user_id}`
- `GET /hub/admin/roles` → the guild's roles `[{"id","name"}]`, read by the bot
- `GET /hub/admin/claims` → `{"claims": [...]}`: every live claim on The Archives, plus any
  tester's claim that holds a shared resource (§5.2), for force-release. Superadmins get
  every live claim. A claim that is not listed for an admin is `404 not_found` to them.
- Every change is audited as `permissions.change`.

Rules:

- **These tiers are for The Archives only.** Every role and user row is stored with the server
  it was set for. Someone who is in two servers has no access in one because of a tier set in
  the other. Access to a test server comes from §4.4 and nothing else.
- `roles`: Discord role id → tier.
- `users`: Discord user id → tier (overrides roles).
- A user with several roles gets the **highest** tier among them.
- `superadmins`: Discord user ids in the hub config file (`HUB_SUPERADMINS`), always `admin`,
  cannot be changed from the board. This is the lock-out escape hatch. They have the
  `admin` tier on every server.
- Default for anyone not listed: `none`.

Changes take effect at the user's next token refresh (at most 10 minutes for access tokens,
60 s for claim tokens).

**Grants** add single scopes on top of a tier, so automation can be given out without making
someone an `admin`:

- `leaguestream:solo` and `leaguestream:replay` can be granted, each on its own, to a Discord
  role or a user of The Archives. No other scope can be granted (`400 invalid_request`).
- A grant counts only for someone whose tier is `producer`. A `viewer` or `none` gains nothing
  from it, and an `admin` already has both.
- `GET /hub/admin/tiers` also returns `"grants": {"roles": [{"id","name","scopes"}], "users": [...]}`.
- `PUT /hub/admin/grants/roles/{role_id}` / `PUT /hub/admin/grants/users/{user_id}` with
  `{"scopes": ["leaguestream:solo"]}` sets the whole list; an empty list removes the grant.
- Audited as `permissions.change`. Changes take effect as for tiers.
- At first, the Staff role of The Archives is granted both.

### 4.4 Servers and testers

The Archives is the only production server. Project Central and Buda's Lounge are **test
servers**, listed in the hub's env file (`HUB_TEST_GUILDS`, Discord server ids). By default
every user has access to The Archives only, and nothing shows them that test servers exist.

A **superadmin** may make a user a **tester** on a test server. Nobody else can, not even an
`admin`, and no Discord role or tier gives access to a test server.

- A tester must be a member of that test server. Being a tester gives nothing on The Archives
  or on another test server.
- A tester has the `producer` scopes on that server **without** `overlay:publish` and
  `leaguestream:pov`: overlays, AutoStream and the POV nodes are shared with real broadcasts. A
  superadmin can allow those per tester (`shared`), which also gives `leaguestream:solo` and
  `leaguestream:replay`. Grants (§4.3) do not count on a test server.
- The hub checks the tester list on every claim create, change and renew. Removing a tester,
  or taking `shared` away, therefore stops them within 60 s; the hub also ends their claims
  that need what they lost. They can still read status until their access token expires (at
  most 10 minutes).

Routes, superadmins only (else `403 not_permitted`):

- `GET /hub/owner/testers` → `{"servers": [{"id","name","testers": [{"id","name","shared"}]}]}`.
  `name` is empty for someone who is not a member of that server.
- `PUT /hub/owner/testers/{server_id}/{user_id}` with `{"shared": false}`
- `DELETE /hub/owner/testers/{server_id}/{user_id}`
- A server that is not a test server → `404 not_found`. A superadmin cannot be made a tester
  (`400 invalid_request`): they already have every server.
- Every change is audited as `testers.change`.

The token pair's `user` (§3.4) and `GET /hub/me` carry `"superadmin": true` for superadmins.
LCA uses it to show the Testers section on its Admin page; the hub enforces it regardless.

---

## 5. Channels and resources

### 5.1 Channels

Configured in the hub (`HUB_CHANNELS`), served by `GET /hub/channels` (public, no auth,
`{"channels": ["thearchiveslol", "thearchiveslol2", "thearchiveslol3"]}`). The names are the
Twitch logins. Services never hardcode the list; they read it from the hub at start-up and
every 5 minutes, and keep the last good list if the hub is unreachable.

### 5.2 Resources

| Resource id | Owned by service | How many holders | Notes |
|---|---|---|---|
| `voicebots` | `voicebots` | one per Discord server, across all channels | Every relay of the claim's server: one pair per team. |
| `overlay:<channel>` | `overlay` | one per channel | Channels are independent; several publish at once. |
| `autostream:<channel>` | `leaguestream` | one per channel, see below | Autostream to that Twitch channel. |
| `threeview` | `leaguestream` | one, see below | The three-lane view. |
| `pov-node:<node>` | `leaguestream` | one per node | Node names from the orchestrator (§5.3). |

A claim belongs to exactly one channel and one Discord server, the one in the access token
that made it. Each server has its own relays, so `voicebots` on a test server never conflicts
with The Archives. `overlay:`, `autostream:`, `threeview` and `pov-node:` are **shared**: they exist once,
and a claim on any server blocks them everywhere.

`overlay:` and `autostream:` resources in a claim must
name that claim's channel. `voicebots`, `threeview` and `pov-node:` may be held by a claim on any
channel.

**Autostream and the three-lane view never run together.** While anyone holds `threeview`, no
`autostream:` resource can be claimed, and the other way round. Asking anyway is
`409 claimed_by_other`, and the conflict names every resource that is in the way. Asking for
both in one claim is `400 invalid_request`.

**Autostreams on different channels run side by side**, each with its own claim, up to one per
node: three.

- An autostream uses one node: it needs `autostream:<channel>` and that `pov-node:<node>`.
- The three-lane view uses three nodes: it needs `threeview` and three `pov-node:` resources.

### 5.3 Node list from the orchestrator

- The hub reads `GET http://192.168.1.20:8080/nodes` every **60 s** with a **read-only**
  orchestrator token (`LOLCAST_READ_TOKEN`, a new token type the orchestrator must add; it
  allows `GET` routes only).
- A node with `role: "pov"` and `enabled: true` becomes `pov-node:<name>` (for example
  `pov-node:node1`). Nodes with another role, or disabled, are not offered.
- A node that disappears while claimed stays in the claim, marked `"available": false`, until
  the claim ends. It is not offered to new claims.
- If the orchestrator is unreachable, the hub keeps the last list and reports
  `"nodes_stale_since"` in `GET /hub/resources`. While the hub itself keeps the machine
  switched off (§11.6), the last list is right: it stays offered, and nothing is stale.

---

## 6. Claims

### 6.1 Rules

- **All or nothing.** A claim is created only if every requested resource is free and the
  user has the matching scope below. Otherwise nothing is claimed.

  | Resource | Scope needed to claim it |
  |---|---|
  | `voicebots` | `voicebots:start` |
  | `overlay:<channel>` | `overlay:publish` |
  | `autostream:<channel>` | `leaguestream:solo` |
  | `threeview` | `leaguestream:pov` |
  | `pov-node:<node>` | `leaguestream:pov` |

  A claim token's `scopes` hold every scope the user has for that token's service.
- **Changeable.** The holder may add or remove resources on a live claim (§6.5); adding is
  also all or nothing.
- **Expiry.** A claim ends **90 s after its last successful renew**. Expiry is evaluated
  whenever claims are read; there is no timer. A hub restart therefore cannot keep a claim
  alive or end one early.
- **One live claim per user, channel and Discord server.** A second create for the same channel
  and server returns the existing claim with `409 already_claimed_by_you`.
- **Force-release** by `hub:admin` ends a claim at once. Services notice within 60 s, when
  the holder's claim tokens expire and renew fails.
- **Same rule for every client.** LCA and web pages both keep a claim only by renewing it. A
  claim made in a web panel renews while that page is open and ends 90 s after the last
  open page stops renewing. There are no hours-long claims.
- **Claims decide what is switched on.** A claim on a LeagueStream resource wakes the machines
  it needs and keeps them on (§11.6). `voicebots` and `overlay:` need none of them.
- **Still using the nodes?** When a claim with LeagueStream resources has had no game, no stream
  and no LeagueStream control action for **1 hour**, the hub asks its holder. Without an answer
  within **5 minutes** those resources leave the claim; the rest of the claim stays. An answer
  starts a new hour.

### 6.2 Resource status — `GET /hub/resources` (access token, `hub:claim` or any `:view`)

```json
{
  "channels": ["thearchiveslol", "thearchiveslol2", "thearchiveslol3"],
  "resources": [
    {"id": "voicebots", "service": "voicebots", "server": "1439…", "available": true,
     "held_by": {"claim_id": "clm_…", "user_id": "1234…", "name": "BigBuda",
                 "channel": "thearchiveslol", "via": "lca", "expires_at": 1797800090}},
    {"id": "overlay:thearchiveslol2", "service": "overlay", "available": true, "held_by": null}
  ],
  "nodes_stale_since": null,
  "power": {
    "machines": [
      {"name": "192.168.1.20", "state": "on", "off_at": null,
       "updated_at": 1797771000, "update_error": null},
      {"name": "node1", "state": "starting", "off_at": null,
       "updated_at": 1797771000, "update_error": null},
      {"name": "node2", "state": "on", "off_at": 1797801800,
       "updated_at": 1797166200, "update_error": "League did not start again"}
    ],
    "held_until": null
  },
  "server_time": 1797800000
}
```

`power` is §11.6: each machine's `state`, and `off_at`, when it will be switched off if nobody
claims it. `updated_at` is when its weekly update last worked (`null`: never), and `update_error`
says why the newest try did not (`null`: it did).

`server` is on `voicebots` entries only. The document shows the `voicebots` entry of the
access token's server; no other server's entry is ever included.

`held_by.via` says where the claim was made: `lca`, or the service id for a web panel
(`svc_voicebots`, `svc_leaguestream`; §8).

`GET /hub/resources/events` streams the same document as Server-Sent Events whenever it
changes (and every 2 s as a keep-alive, so a service can tell its copy is at most 5 s old). LCA and the web panels use it to show changes
within 5 s.

### 6.3 Create — `POST /hub/claims` (access token, `hub:claim`)

Request: `{"channel": "thearchiveslol", "resources": ["voicebots", "overlay:thearchiveslol"]}`

`201`:
```json
{
  "claim": {"id": "clm_…", "server": "1439…", "channel": "thearchiveslol",
            "user_id": "1234…", "name": "BigBuda",
            "resources": ["voicebots", "overlay:thearchiveslol"],
            "created_at": 1797800000, "renewed_at": 1797800000, "expires_at": 1797800090},
  "claim_tokens": {"voicebots": "<jwt>", "overlay": "<jwt>"},
  "renew_every_seconds": 30
}
```

`409 claimed_by_other` names every conflict:
```json
{"ok": false, "error": "claimed_by_other", "detail": "voicebots is held by BigBuda on thearchiveslol",
 "conflicts": [{"resource": "voicebots", "name": "BigBuda", "channel": "thearchiveslol"}]}
```

### 6.4 Renew — `POST /hub/claims/{id}/renew` (access token, holder only)

Returns the claim and fresh `claim_tokens`, exactly as §6.3 `201`, with status `200`.
LCA calls it every **30 s**. On a failed renew (network or 5xx) LCA retries after 5 s and
10 s; the claim survives two missed renews. `410 claim_ended` means the claim is gone
(expired or force-released): LCA stops every integration that needed it and tells the producer.

The claim holds `"answer_by"`: `null`, or the time by which the holder must say that the nodes
are still needed (§6.1). `POST /hub/claims/{id}/still-here` (holder only) is that answer and
returns the claim as above. LCA asks with a sound and a window in front of the others. When the
time runs out, the next renew returns the claim without its LeagueStream resources, and LCA
says why.

A renew also takes out every resource whose scope the holder no longer has, so that it is free for
others. If nothing is left (on a test server: if anything was taken out), the claim ends with
`410 claim_ended`.

### 6.5 Change resources — `PATCH /hub/claims/{id}` (access token, holder only)

Request: `{"add": ["autostream:thearchiveslol"], "remove": ["overlay:thearchiveslol"]}`.
Removing all resources ends the claim. Response as §6.4.

### 6.6 Release — `DELETE /hub/claims/{id}` (holder) → `200 {"ok": true}`

LCA releases on sign-out and on app exit, without being asked. A crash, a lost connection or a PC
that goes to sleep is covered by expiry.

### 6.7 Force-release — `POST /hub/claims/{id}/force-release` (`hub:admin`)

Request: `{"reason": "laptop died"}` (required, 3–200 chars). `200 {"ok": true}`.

---

## 7. Errors

Every party returns errors in one shape, `Content-Type: application/json`:

```json
{"ok": false, "error": "<code>", "detail": "<one sentence for a human>"}
```

| HTTP | `error` | Meaning |
|---|---|---|
| 400 | `invalid_request` | Body or parameters wrong; `detail` names the field |
| 401 | `token_missing` | No bearer token |
| 401 | `token_invalid` | Bad signature, wrong `iss`/`aud`, expired, malformed |
| 403 | `not_permitted` | Token lacks the scope |
| 403 | `claim_required` | State-changing route called with an access token |
| 403 | `gate_refused` | Sign-in or refresh refused by the gate |
| 404 | `not_found` | Unknown claim, channel, node or resource |
| 409 | `claimed_by_other` | Resource held by someone else (with `conflicts`) |
| 409 | `already_claimed_by_you` | Second claim for the same channel (with `claim`) |
| 409 | `not_claimed` | Claim token does not cover this route's resource |
| 409 | `service_busy` | Allowed, but the service cannot do it now (for example the orchestrator already runs an autostream); `detail` says why |
| 410 | `claim_ended` | Claim expired or force-released |
| 429 | `rate_limited` | With `Retry-After` header |
| 501 | `not_implemented` | In the plan, but not built yet (instant replays, §11.3) |
| 502 | `upstream_failed` | A service behind this one failed (portal → orchestrator) |
| 503 | `hub_unavailable` | A web panel could not reach the hub (§8) |

Extra fields are allowed after these three. Clients branch on `error`, never on `detail`.

---

## 8. Service API (web panels acting for their own users)

The VoiceBots panel and LeagueStream portal sign their own browser users in with Discord, then
use the hub for permissions and claims **on that user's behalf**.

- Each such service has a **service credential**: id `svc_voicebots` / `svc_leaguestream` and a
  32-byte secret, created on the hub with `server/hub/manage.py service-create`, stored on the
  service host in its env file (mode 600). The hub keeps the SHA-256 only.
- Sent as `Authorization: Service <id>:<secret>` to routes under `/hub/svc/`.
- A service may act only for a Discord user id that is **currently signed in to that service**;
  it passes it as `X-On-Behalf-Of: <discord id>`. Every call is audited with the service id.
- Routes:
  - `GET /hub/svc/user/<discord id>` → `{"id","name","tier","scopes","servers"}`, where the tier
    and scopes are for The Archives and each `servers` entry is `{"id","name","tier","scopes"}`
    for a server the user has access to (same rules as §4). Cached by the service for 60 s.
  - `POST /hub/svc/claims`, `POST /hub/svc/claims/{id}/renew`, `PATCH /hub/svc/claims/{id}`,
    `DELETE /hub/svc/claims/{id}`, `POST /hub/svc/claims/{id}/still-here` → same as §6 but for the on-behalf-of user, and the response
    carries no `claim_tokens` (the panel enforces claims itself). The claim records `via` =
    the service id. The browser renews through the panel every 30 s while the page is open.
    Create takes an optional `"server"`; without it the claim is on The Archives.
  - `GET /hub/svc/resources` and `/hub/svc/resources/events` → same as §6.2, with one
    `voicebots` entry per server.
- A web user's actions are allowed when the hub says that user holds the resource on that
  server (from the resources stream, at most 5 s old) **and** has the scope.
- If the hub is unreachable, web panels **fail closed** for state-changing actions with
  `503 hub_unavailable` and keep read-only views working.

---

## 9. Rate limits

| Route | Limit |
|---|---|
| `/hub/auth/*` | 10 per minute per IP |
| `/hub/claims*` | 60 per minute per user |
| `/hub/svc/*` | 600 per minute per service |
| `GET /hub/resources/events` | 6 open streams per user |
| any request body to the hub | 64 KB, else `413 invalid_request` |
| Overlay `POST /api/publish` | 30 per minute per channel |
| LeagueStream friend requests | 20 names per minute per node |
| LeagueStream `clock` | 60 per minute per claim |

---

## 10. Audit log

Every party keeps an append-only audit log for state-changing actions. JSON lines, one per
action, 90-day retention:

```json
{"ts": "2026-12-20T21:00:00Z", "actor_id": "1234…", "actor_name": "BigBuda", "via": "lca",
 "claim_id": "clm_…", "channel": "thearchiveslol", "action": "voicebots.mute",
 "target": "relay1", "result": "ok", "detail": ""}
```

- `via`: `lca` (claim token) or the service id (`svc_voicebots`, …) for web users.
- `result`: `ok` or the `error` code.
- Never contains a token, secret, password or full Discord access token.
- The hub's own actions: `auth.sign_in`, `auth.refresh`, `auth.revoke`, `token.reuse_detected`,
  `claim.create`, `claim.renew` (first and every 10th only), `claim.change`, `claim.release`,
  `claim.expire` (recorded when first observed), `claim.force_release`, `permissions.change`,
  `testers.change`, `claim.idle_release`, `power.wake`, `power.off`, `power.failed`, `power.hold`.
- LeagueStream does not audit `clock`; it is sent every few seconds and changes nothing by itself.
- The hub and VoiceBots add `server`, the Discord server id the action was for.

---

## 11. What each service must do

### 11.1 VoiceBots panel

Applies to **every** server the panel manages. The hub decides who may see and use each one
(§4.4); the panel's own `permissions.json`, `claims.json` and `superadmins.json` are retired.

| Route | Scope | Needs the `voicebots` claim |
|---|---|---|
| `GET /api/status`, `GET /api/channels` | `voicebots:view` | no |
| `POST /api/start`, `/api/start-all` | `voicebots:start` | yes |
| `POST /api/stop`, `/api/stop-all` | `voicebots:stop` | yes |
| `POST /api/mute`, `/api/unmute` | `voicebots:mute` | yes |
| `POST /api/reset` | `voicebots:reset` | yes |
| `POST /api/delay`, `/api/clocks`, `/api/clocks/clear` | `voicebots:delay` | yes |
| `POST /api/channels`, `/api/agc` | `voicebots:channels` | yes |
| `GET /api/logs`, `POST /api/delay-split`, `/api/silence-timeout` | `voicebots:admin` | no; cookie sessions only, bearer tokens get `403 not_permitted` |
| `POST /api/claim`, `/api/release` | `hub:claim` | web users only; forwarded to the hub service API (§8) |
| `GET /api/permissions`, `/api/directory`, `POST /api/permissions/*` | — | refused with `400 invalid_request` ("permissions are managed in the hub") |

- Bearer callers (LCA): access token on read routes, claim token on claim routes (§3.5).
- Cookie callers (web users): scopes from `GET /hub/svc/user/<id>`, holder from the hub
  resources stream (§8).
- The server list shows a user only the servers in their `servers` (§8). With one, there is no
  list to choose from.
- `/api/start-all`, `/api/stop-all` and `/api/clocks*` are claim-guarded; today they are not.
- The Archives' bucket of `permissions.json` is copied into the hub once
  (`server/hub/manage.py import-voicebots-permissions`: VoiceBots `viewer` → `viewer`,
  `user` → `producer`, `admin` → `admin`). Access to the test servers is not copied: a
  superadmin adds testers in LCA. The hub's `HUB_SUPERADMINS` replace `superadmins.json`.
- The web page shows the holder of `voicebots` and "via LCA" when the claim was made in LCA.

### 11.2 Overlay relay
- `POST /api/publish?channel=<channel>` requires a claim token with `aud: overlay`,
  `overlay:<channel>` in `resources` and `overlay:publish` in `scopes`, and `channel` in the
  token must equal the query channel.
- Channels come from the hub (§5.1); unknown channels → `404 not_found`.
- State, caches, ETags and stats warm-up are kept **per channel**. No code path reads or
  writes a channel other than the one named in the request.
- `GET /api/state?channel=<channel>` stays public (it is what viewers read).
- The old shared publish token is removed one release after LCA publishing ships.

### 11.3 LeagueStream portal and orchestrator

LCA talks to the portal only. The portal checks the token and passes the action to the
orchestrator. The portal accepts access tokens on read routes and claim tokens on control
routes (§3.5).

| Control action | Needs in the claim | Scope |
|---|---|---|
| `solo_start` | `autostream:<channel>` and `pov-node:<node>` | `leaguestream:solo` |
| `solo_stop`, `solo_scene`, `solo_teams` | `autostream:<channel>` | `leaguestream:solo` |
| `friends_request` | every named `pov-node:<node>` | `leaguestream:pov` |
| `node_recover` | `pov-node:<node>` | `leaguestream:pov` |
| `nodes_attach`, `nodes_detach` | `threeview` and every named `pov-node:<node>` | `leaguestream:pov` |
| `view_start`, `view_stop`, `view_players`, `view_sync`, `clock` | `threeview` | `leaguestream:pov` |
| `replay_start`, `replay_stop` | one `pov-node:<node>` | `leaguestream:replay` |

- The portal's single-cast claim lock is retired; claims come from the hub (§8 for web users).
- The orchestrator adds a read-only token type for the hub (§5.3). LCA never receives any
  orchestrator token.
- **One kind at a time.** The orchestrator itself also refuses an autostream while nodes are
  attached for the three-lane view, and the other way round, with `409 service_busy`.
- **One autostream per channel and per node.** Up to three run at once, and each one starts,
  fails and stops without touching the others. A second one on the same channel or node is
  `409 service_busy`.
- **Sessions outlive LCA.** A claim that ends stops nobody's broadcast: the session keeps
  running, and whoever claims the same resources next can control or stop it.
- The existing code-based match flow (`/matches`) stays as it is and is not used by LCA.

**Video path.** Nodes send their picture to the media server on `192.168.1.20` and nowhere
else. That machine alone sends to Twitch. A Twitch stream key never leaves it and is never sent
to a node.

**Node recovery.** `node_recover {"node", "action"}` gets a node that acts up working again. It
answers at once; `GET /producer/api/nodes/<node>/recover` shows how it goes.

| `action` | What it does | Ready within |
|---|---|---|
| `agent` | Restarts the node's agent. A running game stays open | 90 s |
| `client` | Closes the game and restarts League and the agent | 240 s |
| `reboot` | Restarts Windows, or switches on a node that is off | 600 s |

- The orchestrator does this without the node's agent, because the agent may be what is broken.
  Its key on the nodes can do these three things and nothing else.
- `phase` is `running`, `ready` or `failed`. A failure names the next step. When Vanguard does
  not start, that is always `reboot`.
- It is allowed while the node is in use, because that is when it is needed. LCA asks first,
  except for `agent`. A second recovery of the same node is `409 service_busy`.

**Autostream.** One node joins by **tournament code** and spectates with the automatic
camera. On `192.168.1.20` the channel's own OBS puts that picture in its scenes and sends the
result to the claimed Twitch channel.

**Scenes.** An autostream looks like a produced broadcast, with our own graphics, animations and
transitions.

- Each running autostream has its own OBS on `192.168.1.20`, with its own settings and stream
  key. A crash of one does not reach another.
- The scenes come from a **scene set**: an OBS scene collection with its images, videos, fonts
  and transitions, made in normal OBS and imported on the server. Each channel uses one scene
  set; several channels may use the same one. A set is checked at import, and one that names a
  missing file, or needs something OBS on Linux does not have, is refused with the reason.
- The stream goes live with `Starting` when the autostream starts, and waits up to 90 minutes
  for each game.
- A scene set has these scenes, by name.

  | Scene | Shown |
  |---|---|
  | `Starting` | from the start of the stream |
  | `Draft` | when the producer shows it, until champion select starts |
  | `Waiting` | from champion select until the game is on the node's screen |
  | `Game` | while the game runs |
  | `Break` | after a game, until the producer shows `Draft` or champion select starts |
  | `Ending` | after the last map, for 60 s, then the stream ends |
  | `Technical` | when the node's picture is lost during the game, until it is back |

  Other scenes are allowed and are only shown by hand.
- The scenes change by themselves, with the transitions set in the scene set. The producer can
  show any scene with `solo_scene {"scene": "Break"}`. It stays until `{"scene": "auto"}`,
  except `Draft`, which gives way by itself when champion select or the game starts.
- The state shows the current scene, the scenes of the set, and whether the scene was chosen by
  hand.
- **Teams.** `solo_teams {"best_of": 3, "blue": {"name", "logo", "score"}, "red": {…}}` fills in
  the scenes and can be sent at any time. `best_of` is 1, 3 or 5; `score` is 0 to 3; `logo` is
  one of the logos the state lists, or `null`. Teams that change sides are sent again, swapped.
  Later the names, logos and scores come from The Archives' website by themselves.
- **Sources with these names** are filled in, in any scene, and may be left out: `Game feed`
  (the node's picture), `Draft page`, `Blue name`, `Red name`, `Blue score`, `Red score`,
  `Blue logo`, `Red logo`, `Best of 3`, `Best of 5` (the one that fits is shown), `Music` and
  `Music title`. `Game` must have `Game feed`.
- **Draft page.** Each channel has its own drafter.lol stream page. The teams' draft is linked
  to it on that website. Its address is stored with the channel like a stream key: never in a
  log, a state or a commit.
- **Music** is played from the tracks copied to `192.168.1.20`, in random order, in the scenes
  that hold `Music`. Without tracks those scenes are silent.

**Three-lane view.** Three nodes join through the **friends list**, because a tournament lobby
has only four spectator slots and the producers need them.

1. `friends_request`: each node sends friend requests to the players the producer listed.
2. `nodes_attach`: each node spectates the game through any one of its accepted friends from
   that list. One accepted friend per node is enough, and once in the game a node can follow
   any player. All three nodes must land in the same game, or the attach fails and says why.
   The lobby must let everyone spectate (`AllAllowed` on the tournament code). In any other
   lobby the friends list cannot be used, and the attach says that this is the reason.
3. `view_start`: each node locks its camera to one player, and `192.168.1.20` stitches the
   three pictures into one feed: lane 1, 2 and 3 from left to right.
   - The default is blue side Top, Mid and ADC. The producer can choose red side, or any player
     for any lane, before the start and while it runs (`view_players`).
   - If the game does not report the players' roles there is no default, and the producer must
     choose.
4. The feed is not sent to Twitch. The producer adds it to OBS and decides when it is on air.

**Clock sync.** The spectator delay varies, so nothing assumes a fixed number.

- The producer's spectator clock is the reference. While `threeview` is held, LCA sends
  `clock` every 5 s: `{"match_id", "game_time", "age_ms", "trim"}`. `age_ms` is how old the
  reading was when it was sent. `trim` (−10 to +10 s) is the producer's fine adjustment, for
  the time the feed takes to reach OBS.
- `view_start` and `view_sync` hold each lane back so that it matches that clock. The target is
  1 s or better.
- A picture can be held back but never moved ahead. If a node is behind the producer's clock,
  the view still starts, and its state says `behind` and by how many seconds. LCA shows that to
  the producer.
- The state always shows each lane's current offset. It never re-syncs by itself, because a
  sync is visible in the feed; LCA asks for one when the offset passes 3 s.
- A clock from a different game than the nodes' is ignored and shown as `wrong_game`.

**The feed in OBS.** LCA serves the three-lane feed on the producer's PC as a page for an OBS
Browser Source (`http://127.0.0.1:<port>/threeview`). The page is transparent when there is no
feed.

- The video comes by WebRTC straight from the media server on `192.168.1.20`
  (`media.budaslounge.com`, UDP 8189). It does not pass through Cloudflare.
- LCA sets the connection up for the page (WHEP) at `https://lca.budaslounge.com/stream/whep/`,
  with a read credential kept in memory. OBS never gets the credential, and it is never sent
  unencrypted over the internet.
- There is no second route. If the producer's network blocks the video, LCA says so.

**Multiview page.** `https://lca.budaslounge.com/producer/multiview` in the portal, behind the
portal's Discord login, shows the stitched feed and each node's own feed. The stream read
credential is fetched by the page's script and kept in memory; it never appears in the URL.

**Instant replays are a stub.** `replay_start` and `replay_stop` check the claim and scope,
then answer `501 not_implemented`. The state has `"replay": {"available": false}`, and LCA
shows the section as planned, with nothing to press. The design comes later in its own contract
change: one node watches the kill feed and timeline.

### 11.4 Media server
- `GET /music/manifest.json` and `/media/*` accept an access token with `media:read`.
- The legacy shared token keeps working for one release, then is disabled.

### 11.5 LCA
- Producer role only.
- Shows a server choice only when the user has more than one server (§3.4), and a clear "TEST
  SERVER" marker while one is chosen.
- The Admin page has a Testers section for superadmins (§4.4).
- Never stores tokens outside Credential Manager (refresh) and memory (access, claim).
- Stops every integration within 5 s of `410 claim_ended` or of the producer releasing.

### 11.6 Power: the machines are off when nobody needs them

`192.168.1.20` and the nodes are switched off while they are not used, because of the heat in
the rack. The hub decides this. It runs on `192.168.1.9`, which is always on, and it knows the
claims. VoiceBots, the overlays and the music also run there and never need the other machines.

**In use.** A machine is in use while any of these is true:

| | Node | `192.168.1.20` |
|---|---|---|
| A live claim | names that node | holds any LeagueStream resource |
| Work that is running, with or without a claim | a game on its screen, an attach, a view, an autostream or a recovery | the same, on any node, or a stream to Twitch |
| Other machines | | any node is on |
| A hold (below) | yes | yes |

LCA being open with such a claim is therefore enough. Matches start late, and nothing is
switched off while a producer waits.

**Switching on.**

- A claim on a LeagueStream resource wakes `192.168.1.20` and the nodes in the claim at once.
  Nodes that nobody claimed stay off. The hub sends the Wake-on-LAN packets to all of them
  itself, so that they start side by side.
- `state` is `off`, `starting`, `on`, `updating`, `stopping` or `failed`. A node is `on` when its agent
  answers and League is ready. LCA shows "Starting up" until then, and control actions answer
  `409 service_busy`.
- The packet is repeated every 30 s. A machine that is not `on` after 10 minutes is `failed`,
  and LCA names it and what to do. The hub keeps trying while the claim lives.
- The hub learns the nodes' network addresses from the orchestrator and remembers them.

**Switching off.**

- When a machine stops being in use, a countdown of **30 minutes** starts. Any use ends the
  countdown, and the next one starts from the full 30 minutes.
- Nodes go first. `192.168.1.20` goes when its own countdown has ended and every node is off.
- **Never on a guess.** The hub switches off only what it has checked within the last minute. If
  it cannot tell whether a machine is in use, the machine stays on. This includes a hub that
  has just started: it begins with a full countdown.
- **The orchestrator has the last word.** It checks its sessions and the node's screen again and
  refuses with `409 service_busy` if anything runs. It never forces a game closed.
- A claim that comes while a machine is `stopping` is accepted. The hub waits until the machine
  is off, then wakes it.
- A broadcast that is still running when LCA closes is finished first (§11.3). The countdown
  starts after it.

**Rights.** The hub gets a power token for the orchestrator (`LOLCAST_POWER_TOKEN`). It allows
switching off the nodes and `192.168.1.20`, and nothing else. The orchestrator does not run as an
administrator: it leaves a request, and a small system service that can only switch the machine
off carries it out.

**Hold.** A superadmin can keep the machines on for up to 24 hours, for maintenance and tests, in
LCA's Admin page. Holding also wakes them. It ends by itself. The route is
`PUT /hub/owner/power/hold` with `{"hours": 4}` (0 to 24, 0 ends it), superadmins only, and it
returns `{"ok": true, "held_until": …}`. With `HUB_POWER_MODE=off` it answers `409 service_busy`.

**Weekly update.** Every Thursday at 04:30 Pacific time the hub wakes all machines and has them
updated and restarted. This is the only time they update: Windows and Ubuntu do not install
anything by themselves on other days, so that no update runs during a cast. Only the small
virus definitions still come by themselves.

- **What.** The nodes get League and the Windows updates that Microsoft marks as normal ones.
  `192.168.1.20` gets the updates of Ubuntu itself. Drivers, firmware, optional updates, new
  versions of Windows or Ubuntu, and OBS are never installed this way.
- **Order.** The nodes go first, all at the same time. A node is done when nothing is left to
  install, it has restarted and League is ready again. It is then switched off without the 30
  minutes. `192.168.1.20` follows when the nodes are done, restarts, and is switched off last.
- **Claims win.** A claim is always accepted. The hub then starts no further update or restart on
  any machine. An update that is being installed is finished first, and the machine is `updating`
  until then. LCA says so.
- **Two hours.** Nothing new starts after 2 hours. No machine is switched off in the middle of an
  installation.
- **Missed or failed.** When the machines are claimed or held at 04:30, or an update was stopped or
  failed, the hub tries again the next morning at 04:30, and so on until it worked. It wakes only
  the machines that still need it, and `192.168.1.20`. LCA's Admin page shows for each machine
  when its update last worked, and what went wrong since.
- **Rights.** The power token also allows starting and stopping this update, and nothing else about
  it can be chosen from outside. On each machine a small system job with a fixed task does the
  work. The orchestrator and the node agents still do not run as administrators.

**Setting.** `HUB_POWER_MODE` is `off`, `watch` or `on`. With `watch` the hub only writes to the
audit log what it would have done.

---

## 12. Sequences

### 12.1 Claim and act (LCA)
```
LCA ── POST /hub/claims {channel, resources} ──▶ Hub
LCA ◀── claim + claim_tokens{voicebots, overlay} ──
LCA ── POST /api/mute  Bearer <voicebots claim token> ──▶ VoiceBots  (verifies offline)
every 30 s:  LCA ── POST /hub/claims/{id}/renew ──▶ Hub ── fresh claim_tokens ──▶ LCA
```

### 12.2 Web user acts in the VoiceBots panel
```
Browser ── POST /api/mute (cookie) ──▶ VoiceBots
VoiceBots: holder of "voicebots" == this user? (resources stream ≤ 5 s old)
           scopes from GET /hub/svc/user/<id> (cached 60 s) include voicebots:mute?
VoiceBots ── act, audit via=svc_voicebots
```

### 12.3 Three-lane view
```
LCA ── claim threeview + 3 × pov-node ──▶ Hub
LCA ── friends_request (player list) ──▶ Portal ──▶ Orchestrator ──▶ 3 nodes
       players accept; LCA shows which nodes have a friend
LCA ── nodes_attach ──▶ …  nodes spectate the same game
LCA ── clock every 5 s ──▶ …
LCA ── view_start ──▶ …  lanes held to the producer's clock, stitched on 192.168.1.20
OBS ◀── http://127.0.0.1:<port>/threeview (LCA) ◀── the feed
```

### 12.4 Force-release
```
Admin ── POST /hub/claims/{id}/force-release ──▶ Hub
LCA next renew ──▶ 410 claim_ended ──▶ LCA stops integrations
Services: the holder's claim tokens expire within 60 s; web panels see it on the stream within 5 s
```

---

## 13. Decisions log

| # | Decision | Why |
|---|---|---|
| D1 | One hub for identity, permissions and claims | The three projects were built alone; one source of truth stops them drifting |
| D2 | Claim tokens of 60 s, renewed every 30 s; claims end 90 s after the last renew | Services never call the hub per action; a crashed laptop frees its claim in 90 s; two missed renews are tolerated |
| D3 | Web panels can still claim, through the hub on the user's behalf | Both entry points work and always agree |
| D4 | The hub decides all permissions; services enforce token scopes | One permission table instead of three |
| D5 | POV node list comes from the orchestrator via a read-only token | Always in sync without giving the hub control rights |
| D6 | Overlay channels are independent resources | Several games can be on air at once with no cross-contamination |
| D7 | Refresh tokens rotate with reuse detection, stored only in Credential Manager | A stolen refresh token is caught on first reuse |
| D8 | The hub governs every VoiceBots server; The Archives is everyone's default, and test servers are for testers a superadmin adds (replaces "one governed server", 1.1.0) | The owner controls test access in one place, and other users never see the test servers |
| D9 | Web claims renew while the page is open and end 90 s after it closes | One expiry rule for every client; no forgotten all-night claims |
| D10 | The three-lane view joins through the friends list; autostream joins by tournament code | A lobby has four spectator slots, which the producers need. An autostream takes only one |
| D11 | The multiview link is a portal page behind Discord login, with no token in the URL | A copied or leaked link gives nobody access to the feeds |
| D12 | Autostream also claims the node it runs on | No two sessions can fight over the same node |
| D13 | A token acts on one Discord server, and tiers, testers and VoiceBots claims are stored per server | Some users are in both a test server and The Archives; access must never carry over |
| D14 | Testers cannot reach overlays, AutoStream or POV nodes unless a superadmin allows it per person | Those are shared with real broadcasts |
| D15 | Autostream and the three-lane view never run together; up to three autostreams do (replaces "one autostream", 1.3.0) | There are three nodes: the three-lane view needs all of them, an autostream needs one |
| D16 | Autostream and replays are granted per role or user, not part of `producer` | Automation goes to a small group: Staff now, a Production Manager role later |
| D17 | Only `192.168.1.20` sends to Twitch and holds stream keys | One machine does the broadcast, and nothing depends on anyone's PC |
| D18 | Lanes follow the producer's spectator clock | The producer's picture is what is on air, and the spectator delay varies |
| D19 | The three-lane feed goes to the producer's OBS, not to Twitch | The producer decides when it is on air |
| D20 | Each autostream has its own OBS on `192.168.1.20`, with scenes made in normal OBS | Our custom scenes, animations and transitions are made for OBS, and separate copies keep the streams independent |
| D21 | An autostream follows the flow of a normal cast: starting, draft, waiting, game, break | Viewers see the broadcast they know. The draft happens on a website the nodes cannot see, so the producer shows it |
| D22 | The three-lane feed reaches OBS by WebRTC, straight from `192.168.1.20` | It arrives sooner and steadier than HLS, and Cloudflare's terms do not allow video on the service our web address uses |
| D23 | The hub switches the machines on and off, by claims, with 30 minutes of patience | The rack gets hot. The hub is always on and knows who needs what |
| D24 | Only claims that need the machines count, and an idle one is asked about after 1 hour | A forgotten LCA must not keep the rack warm all night. A producer waiting for a late match only has to click once |
| D25 | The hub may switch machines off, with a token for only that (extends D5) | Someone must do it while no producer is there, and it still cannot control nodes or streams |
| D26 | The machines update only in the weekly window, and the hub repeats it every morning until it worked | An update during a cast costs performance or a restart. Repeating it keeps security updates from being missed for weeks |
