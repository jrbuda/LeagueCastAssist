# LCA integration contract

**Status:** agreed (LeagueCastAssist#8). **Version:** 1.1.0.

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
| **LeagueStream orchestrator** | `jrbuda/LeagueStream`, `orchestrator/` | `http://192.168.1.20:8080` (LAN only) | Nodes, matches, streams. Never called by LCA directly |
| **POV nodes** | `jrbuda/LeagueStream`, `agent/` | `192.168.1.31`, `.32`, `.33` (LAN only) | Spectate and publish. Called only by the orchestrator |
| **Media server** | `jrbuda/LeagueCastAssist`, `server/lca_server.py` | `https://lca.budaslounge.com/` | Music catalog and files |

Service names used in tokens (`aud`) and in this document:
`hub`, `voicebots`, `overlay`, `leaguestream`, `media`.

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

A user may sign in only if **all** hold:

- member of The Archives guild (`HUB_DISCORD_GUILD_ID`);
- resolves to a tier other than `none` under §4.

Membership and roles are read by the hub's own Discord bot (`HUB_DISCORD_BOT_TOKEN`, the bot
of the hub's Discord application, added to the guild with no permissions) with
`GET /guilds/{guild}/members/{user}`. `404` means not a member. Results are cached for 60 s.

Refusals show a page naming the reason (`not a member of The Archives`,
`no LCA access for your roles`). The gate is re-evaluated on every refresh (§3.4); a user who
loses the role loses access at their next refresh.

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
  "tier": "producer",
  "scopes": ["voicebots:view", "voicebots:start", "…"],
  "iat": 1797800000, "nbf": 1797800000, "exp": 1797800600,
  "jti": "base64url 16 bytes",
  "typ": "access"
}
```

- `sub` is the Discord user id as a string.
- Lifetime **10 minutes**.
- `scopes` is the full list from §4 for this user at the moment of issue.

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
  "user": {"id": "1234…", "name": "BigBuda", "tier": "producer", "scopes": ["…"]}
}
```

- Refresh token: opaque, 32 random bytes, base64url, prefix `rt_`. Stored by the hub as
  SHA-256 only. Lifetime **14 days**. **Rotated on every use**: the old one is dead.
- **Reuse detection:** presenting an already-rotated refresh token revokes every refresh
  token in that sign-in (the "family") and records `token.reuse_detected` in the audit log.
- `POST /hub/auth/refresh` `{"refresh_token":"rt_…"}`. Re-runs the gate (§2.3).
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
| `hub:admin` | Admin API (§4.3), force-release any claim |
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
| `leaguestream:solo` | Solo autostream start / stop |
| `leaguestream:pov` | Friend invites, attach nodes, Multi-POV start / stop |
| `media:read` | Music manifest and files |

### 4.2 Tiers

| Tier | Scopes |
|---|---|
| `none` | none (cannot sign in) |
| `viewer` | every `:view` scope, `media:read` |
| `producer` | everything except `hub:admin` and `voicebots:admin` |
| `admin` | everything |

### 4.3 Mapping users to tiers

Stored in the hub database. Edited through the hub admin API (`hub:admin` only), which the
LCA Admin page uses, or with `server/hub/manage.py` on the server:

- `GET /hub/admin/tiers` → `{"roles": [{"id","name","tier"}], "users": [{"id","name","tier"}], "superadmins": ["…"]}`
- `PUT /hub/admin/tiers/roles/{role_id}` / `PUT /hub/admin/tiers/users/{user_id}` with `{"tier": "viewer"}`
- `DELETE /hub/admin/tiers/roles/{role_id}` / `DELETE /hub/admin/tiers/users/{user_id}`
- `GET /hub/admin/roles` → the guild's roles `[{"id","name"}]`, read by the bot
- `GET /hub/admin/claims` → every live claim, for force-release
- Every change is audited as `permissions.change`.

Rules:

- **A tier belongs to one Discord server.** Every role and user row is stored with the server
  it was set for, and the hub reads only the rows of the server it governs (§4.4). Someone
  who is in two servers has no access in one because of a tier set in the other.
- `roles`: Discord role id → tier.
- `users`: Discord user id → tier (overrides roles).
- A user with several roles gets the **highest** tier among them.
- `superadmins`: Discord user ids in the hub config file (`HUB_SUPERADMINS`), always `admin`,
  cannot be changed from the board. This is the lock-out escape hatch.
- Default for anyone not listed: `none`.

Changes take effect at the user's next token refresh (at most 10 minutes for access tokens,
60 s for claim tokens).

### 4.4 Where the hub's permissions apply in VoiceBots

The VoiceBots panel manages several Discord servers. The hub governs **one** of them: the
server whose id is `HUB_GUILD_ID` in the panel's env file, which must equal the hub's
`HUB_DISCORD_GUILD_ID`. Today that is Buda's Lounge, standing in for The Archives; switching
to The Archives is an env change on both hosts, not a code change. The Archives is the only
production server; the others are for testing. Tiers set while testing stay with the test
server (§4.3), so The Archives starts with its own and nothing carries over.

- On the hub-governed server, permissions and claims come from the hub only.
- Every other server (for example Project Central, the test server) keeps the panel's own
  `permissions.json`, `claims.json` and `superadmins.json`, unchanged.
- Hub tokens act only on the hub-governed server. A bearer request naming another server is
  refused with `403 not_permitted`.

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
| `voicebots` | `voicebots` | one, across all channels | Every relay of the hub-governed server (§4.4): one pair per team. |
| `overlay:<channel>` | `overlay` | one per channel | Channels are independent; several publish at once. |
| `autostream:<channel>` | `leaguestream` | one per channel | Solo autostream to that Twitch channel. |
| `pov-node:<node>` | `leaguestream` | one per node | Node names from the orchestrator (§5.3). |

A claim belongs to exactly one channel. `overlay:` and `autostream:` resources in a claim must
name that claim's channel. `voicebots` and `pov-node:` may be held by a claim on any channel.

Solo autostream runs on a node, so starting it needs **both** `autostream:<channel>` and the
`pov-node:<node>` it runs on. Multi-POV needs the `pov-node:` resources it uses.

### 5.3 Node list from the orchestrator

- The hub reads `GET http://192.168.1.20:8080/nodes` every **60 s** with a **read-only**
  orchestrator token (`LOLCAST_READ_TOKEN`, a new token type the orchestrator must add; it
  allows `GET` routes only).
- A node with `role: "pov"` and `enabled: true` becomes `pov-node:<name>` (for example
  `pov-node:node1`). Nodes with another role, or disabled, are not offered.
- A node that disappears while claimed stays in the claim, marked `"available": false`, until
  the claim ends. It is not offered to new claims.
- If the orchestrator is unreachable, the hub keeps the last list and reports
  `"nodes_stale_since"` in `GET /hub/resources`.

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
  | `pov-node:<node>` | `leaguestream:pov` |

  A claim token's `scopes` hold every scope the user has for that token's service.
- **Changeable.** The holder may add or remove resources on a live claim (§6.5); adding is
  also all or nothing.
- **Expiry.** A claim ends **90 s after its last successful renew**. Expiry is evaluated
  whenever claims are read; there is no timer. A hub restart therefore cannot keep a claim
  alive or end one early.
- **One live claim per user per channel.** A second create for the same channel returns the
  existing claim with `409 already_claimed_by_you`.
- **Force-release** by `hub:admin` ends a claim at once. Services notice within 60 s, when
  the holder's claim tokens expire and renew fails.
- **Same rule for every client.** LCA and web pages both keep a claim only by renewing it. A
  claim made in a web panel renews while that page is open and ends 90 s after the last
  open page stops renewing. There are no hours-long claims.

### 6.2 Resource status — `GET /hub/resources` (access token, `hub:claim` or any `:view`)

```json
{
  "channels": ["thearchiveslol", "thearchiveslol2", "thearchiveslol3"],
  "resources": [
    {"id": "voicebots", "service": "voicebots", "available": true,
     "held_by": {"claim_id": "clm_…", "user_id": "1234…", "name": "BigBuda",
                 "channel": "thearchiveslol", "via": "lca", "expires_at": 1797800090}},
    {"id": "overlay:thearchiveslol2", "service": "overlay", "available": true, "held_by": null}
  ],
  "nodes_stale_since": null,
  "server_time": 1797800000
}
```

`held_by.via` says where the claim was made: `lca`, or the service id for a web panel
(`svc_voicebots`, `svc_leaguestream`; §8).

`GET /hub/resources/events` streams the same document as Server-Sent Events whenever it
changes (and every 15 s as a keep-alive). LCA and the web panels use it to show changes
within 5 s.

### 6.3 Create — `POST /hub/claims` (access token, `hub:claim`)

Request: `{"channel": "thearchiveslol", "resources": ["voicebots", "overlay:thearchiveslol"]}`

`201`:
```json
{
  "claim": {"id": "clm_…", "channel": "thearchiveslol", "user_id": "1234…", "name": "BigBuda",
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

### 6.5 Change resources — `PATCH /hub/claims/{id}` (access token, holder only)

Request: `{"add": ["autostream:thearchiveslol"], "remove": ["overlay:thearchiveslol"]}`.
Removing all resources ends the claim. Response as §6.4.

### 6.6 Release — `DELETE /hub/claims/{id}` (holder) → `200 {"ok": true}`

LCA releases on sign-out and on app exit. A crash is covered by expiry.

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
| 409 | `service_busy` | Allowed, but the service cannot do it now (for example the orchestrator already runs a solo session); `detail` says why |
| 410 | `claim_ended` | Claim expired or force-released |
| 429 | `rate_limited` | With `Retry-After` header |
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
  - `GET /hub/svc/user/<discord id>` → `{"tier","scopes"}` (same rules as §4). Cached by the
    service for 60 s.
  - `POST /hub/svc/claims`, `POST /hub/svc/claims/{id}/renew`, `PATCH /hub/svc/claims/{id}`,
    `DELETE /hub/svc/claims/{id}` → same as §6 but for the on-behalf-of user, and the response
    carries no `claim_tokens` (the panel enforces claims itself). The claim records `via` =
    the service id. The browser renews through the panel every 30 s while the page is open.
  - `GET /hub/svc/resources` and `/hub/svc/resources/events` → same as §6.2.
- A web user's actions are allowed when the hub says that user holds the resource (from the
  resources stream, at most 5 s old) **and** has the scope.
- If the hub is unreachable, web panels **fail closed** for state-changing actions with
  `503 hub_unavailable` and keep read-only views working.

---

## 9. Rate limits

| Route | Limit |
|---|---|
| `/hub/auth/*` | 10 per minute per IP |
| `/hub/claims*` | 60 per minute per user |
| `/hub/svc/*` | 600 per minute per service |
| Overlay `POST /api/publish` | 30 per minute per channel |
| LeagueStream friend invites | 20 names per minute per node |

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
  `claim.expire` (recorded when first observed), `claim.force_release`, `permissions.change`.

---

## 11. What each service must do

### 11.1 VoiceBots panel

Applies to the hub-governed server only (§4.4). Other servers are untouched.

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
| `GET /api/permissions`, `/api/directory`, `POST /api/permissions/*` | — | refused with `400 invalid_request` ("permissions for this server are managed in the hub") |

- Bearer callers (LCA): access token on read routes, claim token on claim routes (§3.5).
- Cookie callers (web users): scopes from `GET /hub/svc/user/<id>`, holder from the hub
  resources stream (§8).
- `/api/start-all`, `/api/stop-all` and `/api/clocks*` are claim-guarded on this server; today
  they are not.
- The hub-governed server's bucket of `permissions.json` is copied into the hub once
  (`server/hub/manage.py import-voicebots-permissions`: VoiceBots `viewer` → `viewer`,
  `user` → `producer`, `admin` → `admin`). The panel's own superadmins stay for the other
  servers; for the hub-governed server the hub's `HUB_SUPERADMINS` apply.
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
- Portal accepts access tokens on read routes and claim tokens on control routes (§3.5).
  - `solo_start` → `autostream:<channel>` + `pov-node:<node>` + `leaguestream:solo`.
  - `solo_stop` → `autostream:<channel>` + `leaguestream:solo`.
  - Friend invites, POV start / stop → every named `pov-node:<node>` + `leaguestream:pov`.
- The portal's single-cast claim lock is retired; claims come from the hub (§8 for web users).
- The orchestrator adds a read-only token type for the hub (§5.3). LCA never receives any
  orchestrator token.
- **Multi-POV joins through the friends list.** Each node sends friend requests to the
  players the producer entered, then spectates the game of the player it is assigned to
  (`POST /spectate/buddy` on the agent), locks the camera to that player and publishes to its
  own feed path. No tournament code is involved. The existing code-based match flow
  (`/matches`) stays as it is and is not used by LCA.
- **Multiview page.** `https://lca.budaslounge.com/producer/multiview` in the portal, behind the
  portal's Discord login. It shows the feeds of the running Multi-POV session. The stream
  read token is fetched by the page's script and kept in memory; it never appears in the
  URL. This is the link LCA copies to the clipboard.

### 11.4 Media server
- `GET /music/manifest.json` and `/media/*` accept an access token with `media:read`.
- The legacy shared token keeps working for one release, then is disabled.

### 11.5 LCA
- Producer role only.
- Never stores tokens outside Credential Manager (refresh) and memory (access, claim).
- Stops every integration within 5 s of `410 claim_ended` or of the producer releasing.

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

### 12.3 Force-release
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
| D8 | In VoiceBots the hub governs only the server named by `HUB_GUILD_ID`; other servers keep local permissions | The test server stays independent of the live permission set |
| D9 | Web claims renew while the page is open and end 90 s after it closes | One expiry rule for every client; no forgotten all-night claims |
| D10 | Multi-POV joins through the friends list, never a tournament code | Works for any observable game, and is the method proven live on the nodes |
| D11 | The multiview link is a portal page behind Discord login, with no token in the URL | A copied or leaked link gives nobody access to the feeds |
| D12 | Solo autostream also claims the node it runs on | Solo and Multi-POV can never fight over the same node |
