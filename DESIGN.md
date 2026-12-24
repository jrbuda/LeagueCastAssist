# LeagueCastAssist Design Document

## Product Goal

LeagueCastAssist is a native Windows desktop companion app for League of Legends tournament casters who spectate custom games directly through the League client. The app consolidates champion, player, ability, item, and item-value information into a low-friction team-vs-team view so casters can reference information quickly without opening external websites or tools.

It also hosts the cast "break music" producer: a music library, weighted playback, an OBS "Now Playing" capture window, and an in-match transport strip. The two surfaces share one window and follow the game state automatically.

## Core Tenets

- Minimal usage friction: launch the app, spectate a custom game, and data appears automatically.
- Custom games only for the first release.
- Native desktop UI; no OBS/browser overlay requirement.
- Read-only integration with Riot local APIs. Do not automate ready checks, picks, bans, swaps, chat, lobby actions, or game actions.
- Data-driven implementation. Champion, ability, item, icon, and tooltip data should come from DataDragon or CommunityDragon, not hardcoded app data.
- Offline-friendly by default through local asset caching, with a first-launch option to use remote assets directly.

## MVP Scope

The MVP should provide:

- League Client detection through the local lockfile.
- Spectated custom-game detection.
- Automatic player, champion, and team population from LCU/live-client data where available.
- Team-vs-team display with both teams visible at once.
- Player cards showing player name, champion name, champion portrait, ability icons, ability names, and compact item icons.
- Ability click behavior that opens an in-app detail panel formatted close to in-game tooltips.
- Item hover behavior for quick item name/cost information.
- Item click behavior that opens a full item detail panel.
- Item-value graph with toggles for team totals, selected-player comparison, and kills.
- Manual fallback for team/player display names when automatic data is missing or wrong.
- Standard dark-mode visual style.
- Break-music producer: music library, weighted no-repeat playback, OBS now-playing window, and configurable auto-focus between the match and music pages.

Draft visualization is explicitly out of scope for MVP because the group already has an external draft tool.

## User Experience

### Control (producers)

Producers run a broadcast from the Control tab: sign in with Discord, claim a Twitch channel, then use the
VoiceBots, the viewer overlay, AutoStream, the three-lane view and the nodes. Casters do not see it. What
each part does is in the [producer guide](docs/PRODUCER_GUIDE.md); how the systems talk to each other is in
the [contract](docs/integration/CONTRACT.md).

### Main Window

The main window should use a clear team-vs-team layout:

Default window size is `1600x900`. The team rows are intentionally compact so both teams remain visible without team scrolling at that size.

```text
Blue Team                                    Red Team

Player Name                                  Player Name
Champion Name + Portrait                     Champion Name + Portrait
P: Passive Name                              P: Passive Name
Q: Ability Name                              Q: Ability Name
W: Ability Name                              W: Ability Name
E: Ability Name                              E: Ability Name
R: Ultimate Name                             R: Ultimate Name
[ item icons row ]                           [ item icons row ]

... repeated for 5 players per side ...

Right side:
Ability/item detail panel and match graph controls.
Item Value graph: team totals / multi-player comparison / kills
```

### Player Cards

Each player card should show:

- Player display name.
- Champion name.
- Champion portrait.
- Passive, Q, W, E, and R icons.
- Ability names directly visible next to the icons.
- A compact item icon row.
- Level, KDA, CS, visible inventory item value, and optional later additions such as summoner spells and runes.

Ability names are intentionally first-class UI content because they are harder for casters to remember than item icons.

### Ability Details

Clicking an ability opens an in-app detail panel with:

- Ability icon.
- Ability name.
- Slot: Passive, Q, W, E, or R.
- Tooltip text formatted similarly to League's in-game display.
- Cooldown, cost, range, and scaling details where available.

Riot tooltip data often contains custom tags and placeholders. The app should convert these into readable rich text instead of showing raw markup.

Formatting goals:

- Convert meaningful tags such as `magicDamage`, `physicalDamage`, `trueDamage`, `scaleAP`, `scaleAD`, `status`, `shield`, and `speed` into readable styled spans.
- Strip unsupported internal tags without losing their text content.
- Avoid showing unresolved placeholders such as `@TotalDamage@` when they cannot be resolved cleanly.
- Prefer caster-readable text over exact raw internal text.

### Item Details

Item icons remain compact in the player card.

- Hovering an item shows a quick tooltip with item name and cost when available.
- Clicking an item opens the full detail panel with icon, name, formatted description, stats, cost, and build information where available.

### Item-Value Graph

Exact gold is not expected from the release/live client APIs, so MVP uses item value instead.

Requirements:

- Track each player's visible inventory value over game time.
- Calculate team totals from player item values.
- Graph blue team total vs red team total.
- Toggle to compare one or more selected players' item value over time.
- Label all graph UI as `Item Value`, not `Gold`.
- Sample every 5-10 seconds for MVP.
- Store samples in memory for the current match only.

### Music Player

The main window has two tabs: `Match` and `Music`.

- **Detachable tabs.** Dragging a tab off the tab bar tears that page into its own window; closing the
  window (or `Ctrl+Shift+D`) re-docks it. The page instance is moved, never recreated, so playback and
  widget state survive. Detached state and geometry are persisted.
- **Music page.** Now-playing card with artwork, progress and stream-session stats; one transport row
  (Start Break, Pause, Next Weighted, End Break, volume, OBS output device, producer monitor); the library
  table (title, artist, album, votes, status); one-tap tracks (Silver Scrapes, Echoes, Random Worlds) and a
  recently-played list.
- **In-match strip.** While music is playing or paused, a compact strip above the status bar on the Match
  page shows artwork, title, progress and pause/next/end-break controls.
- **OBS window.** A fixed 500×200 `LeagueCastAssist — Now Playing (OBS)` window showing only the current
  track (the old `!upvote` callout page was removed — it put a chat prompt on the stream). Window size and
  title are a stable capture contract: the window is created at launch and lives for the whole app session
  (idling on "Waiting for music"), has no close button and ignores close attempts, so an OBS Window Capture
  source is never orphaned. Hiding it from Settings asks for confirmation first, and re-enabling restores
  the same title so OBS re-binds by itself.
- **Playback rules.** Shuffle tracks use the existing weighted picker (vote weight × freshness) with a hard
  floor of five intervening songs before a repeat. Manual tracks (specials, Worlds orchestral, Echoes) play
  once; by default they then hand over to the weighted shuffle (`autoplay_after_manual`), which can be turned
  off so they stop and clear instead.
- **Volume and fades.** The slider is a gain control: `slider_to_gain()` maps position through a selectable
  curve, `db40` by default (0 dB at 100 %, −40 dB span), with `linear`/`squared`/`db60` kept for A/B testing.
  Pause, resume and track changes fade over `fade_ms` (200 ms default) through one shared `fade_to()` primitive;
  volume changes ramp for 100 ms so they do not click. Both are settings, and `End Break` keeps its own longer
  fade.
- **Stream-only routing.** The `Stream only` button is the single routing control, replacing the old
  Monitor toggle and checkbox. **On**, music goes to a virtual audio device that OBS captures and the producer
  hears nothing; **Off**, the music also plays on the default output while still reaching OBS. Virtual
  endpoints (VB-Cable, Voicemod, NVIDIA Broadcast, Steam Streaming) are marked in the output list and picked
  automatically. Choosing a physical output turns the button off again, because a device that is audible
  locally cannot also be captured separately by OBS. When no virtual device exists the page shows a
  `Get a virtual device ›` link that explains the requirement, opens the free option and re-checks on demand,
  and devices installed while the app is running are detected automatically.
- **Auto-focus.** When a game is detected the Match page is shown (and optionally the window raised); when
  the game ends, the Music page takes focus after a grace period. Both directions are independently
  toggleable, and the app never starts audio on its own unless "start music automatically after N seconds"
  is enabled.
- **Library source.** Tracks and artwork come from `lca.budaslounge.com` into `assets/media/`; the app never
  redistributes audio. The service publishes `music/manifest.json` (sha256 + size per file) and the bytes under
  `/media/…`, gated by a token that ships with the app (a door, not a lock). The client checks the manifest on
  launch — deferred while a game is running — and on demand from Settings, downloads only diffs, repairs
  hash mismatches, and quarantines tracks the server no longer lists into `assets/media/_orphaned/` with their
  library rows set to `disabled` (never deleted, so a bad manifest push is recoverable). Play history, sessions
  and votes live in `music.db` beside the app. Server code and deploy steps: `server/README.md`.

### Shared drawing (telestrator)

A third page hosts the cast's collaborative drawing room. Commentators draw locally; nobody sees each
other's screen, only the merged strokes.

- **Drawing surface.** A frameless, always-on-top, translucent overlay window attached to a chosen
  application window by title (the Discord stream popout, or any other). It letterboxes to the stream
  aspect ratio, projects every stroke into a fixed 1920x1080 canvas, and follows the target window's
  position and focus. **Interact** makes the surface click-through so the commentator can keep using the
  application underneath; draw mode captures the pointer.
- **Tools.** Pen with three colours and three widths, whole-stroke eraser (drag to erase), undo (Ctrl+Z),
  manual **Calibrate** (click the video's top-left and bottom-right corners) and **Auto** aspect fitting.
- **Layers.** Each commentator owns one layer. The relay validates every message (stroke count, point
  count, coordinate range, widths) and enforces caps, so one hostile or buggy client cannot exhaust the
  room. A disconnect keeps the layer for a 90-second reconnect window and then removes the entry; a
  deliberate **Stop drawing** removes it at once.
- **Producer controls.** The app's Telestrator page lists layers with Hide/Clear/Remove and a global
  Clear all, and shows the two capture links. A browser control page exposes the same actions.
- **OBS contract.** A single transparent Browser Source at `/overlay?room=<key>`; the page scales every
  layer to its own viewport, so 1080p and 720p captures both work.
- **Rooms.** A room is a code two people type, not a server-side account: the relay keeps one hub per
  code, folds capitalisation only (`Friday-Night` == `friday-night`, while `friday night` is refused
  instead of being rewritten), and releases a room after an hour without drawing input. Every room is
  isolated; the code plus an optional room password are the credentials.
- **Identity.** A commentator types a display name (saved locally on that machine) or leaves it blank, in
  which case the relay assigns the first free `casterN`. A name held by a different client instance is
  refused (409) rather than taken over, so nobody can evict a commentator by reusing their name.
- **Transport.** WebSocket JSON (`snapshot`, `hello`, `clear`, `state`, `control`, `error`), protocol
  versioned in `hello`. The app only ever speaks to the hosted relay behind
  `lca.budaslounge.com/telestrator`: producers run no server, and a loopback room would silently exclude
  every other commentator. The same module still runs standalone under systemd for that service.
- **Bounded by construction.** Rooms (64), commentators per room, viewers per room, connections per IP,
  message rate, stroke/point counts and message size are all capped, so an anonymous public relay cannot
  be turned into a memory or CPU amplifier. Cross-origin WebSocket handshakes are refused, so a random
  web page cannot drive the relay on a commentator's behalf.

### Debug Simulation

A hidden debug workflow is available under `File > Debug` for validation and production hardening:

- `Simulate Champion Setup...` opens champion dropdowns for all 10 player slots.
- Starting simulation pauses live Riot polling and builds a `MatchState` from static champion data.
- Simulated players use the normal team/player cards, ability detail panel, image loading, and graph UI.
- `Stop Simulation` resumes live polling.

This exists to quickly validate champion ability formatting without needing a custom game with specific champions.

## Data Sources

### Live Client Data API

During an active spectated game, use the local Live Client Data API:

- `GET https://127.0.0.1:2999/liveclientdata/allgamedata`
- `GET https://127.0.0.1:2999/liveclientdata/playerlist`
- `GET https://127.0.0.1:2999/liveclientdata/eventdata`
- `GET https://127.0.0.1:2999/liveclientdata/gamestats`
- `GET https://127.0.0.1:2999/liveclientdata/playeritems?summonerName={name}`
- `GET https://127.0.0.1:2999/liveclientdata/playerscores?summonerName={name}`

Primary MVP endpoint: `/liveclientdata/allgamedata`.

### LCU API

Before and around the game, use read-only LCU endpoints through lockfile auth:

- `GET /lol-gameflow/v1/gameflow-phase`
- `GET /lol-gameflow/v1/session`
- `GET /lol-lobby/v2/lobby`
- `GET /lol-lobby/v2/lobby/members`
- `GET /lol-champ-select/v1/session`
- `GET /lol-champ-select/v1/session/timer`
- `GET /lol-summoner/v1/current-summoner`

The LCU WebSocket can be used later for event-driven updates. MVP can start with conservative polling.

### Static Data

CommunityDragon should be the preferred static-data source because it exposes rich client-style champion data and asset paths. DataDragon can be used as a fallback when simpler stable data is sufficient.

Useful CommunityDragon paths:

- Champion summary: `https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/v1/champion-summary.json`
- Champion detail: `https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/v1/champions/{championId}.json`
- Items: `https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/v1/items.json`

Asset-path rule:

- `/lol-game-data/assets/<path>` maps to `https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/<lowercased-path>`.

## Asset Storage

On first launch, show a choice:

- Download assets locally, recommended default.
- Use internet assets directly.

Local download mode:

- Best runtime performance.
- More reliable during streams.
- Requires disk space.
- Stores data beside the executable in `assets/`.
- Should include a later cache clear/update option.

Internet mode:

- Uses less disk space.
- Requires network access while using the app.
- Can be slower or less reliable during streams.

## Architecture

```text
LeagueCastAssist.exe
  App Shell
    PySide6 native desktop window
    Status bar for League connection and game state
    GitHub Releases updater for packaged Windows builds

  Data Layer
    ClientDiscovery
    LcuClient
    LiveClient
    StaticDataService
    AssetResolver
    TooltipFormatter
    MatchStateReducer

  Producer Layer
    Hub sign-in, tokens and claims
    Clients for the VoiceBots panel, overlay relay and LeagueStream portal

  Views
    Team-vs-team match overview
    Ability/item detail panel
    Item-value graph
    Settings/first-launch dialog
    Control: claim, VoiceBots, overlay, AutoStream, three-lane view, nodes, admin
    Debug simulation dialog
```

## Component Responsibilities

### ClientDiscovery

- Locate and parse the League Client lockfile.
- Detect whether LCU is reachable.
- Detect whether Live Client Data API is reachable.
- Report user-facing connection status.

### LcuClient

- Perform read-only LCU requests.
- Disable certificate verification for local Riot HTTPS endpoints only.
- Normalize failures into typed errors.
- Never call mutating endpoints.

### LiveClient

- Poll `/liveclientdata/allgamedata` during active games.
- Extract players, champions, items, scores, events, and game time.
- Handle temporary endpoint unavailability during loading/reconnect transitions.

CS source:

- CS is read from `allPlayers[].scores.creepScore`.
- Spectator `activePlayer` is unsupported and does not expose a better direct CS value.
- Small mismatches against the in-game scoreboard are expected because the Live Client Data API updates on its own cadence and spectator data can lag or aggregate camps/summons differently.

Objective source:

- Objective timeline events are derived from `/liveclientdata/eventdata` and the `events.Events` block in `/allgamedata`.
- Current spectator payloads can emit turret events while omitting dragon, baron, herald, voidgrub, Atakhan, or inhibitor events even after those objectives occur in-game.
- LCU spectate endpoints expose launch/config metadata, and match-history/replay timelines are unavailable during live spectate. Observer REST exposes encrypted chunk/keyframe data but no stable objective summary API.
- The objective graph remains a debug-only view until Riot exposes reliable live objective events locally. The app should not invent exact objective timing when the spectator payload does not include it.

### StaticDataService

- Download and cache champion summary, champion details, items, and asset metadata.
- Store downloaded local assets beside the running executable under `assets/`.
- Provide lookup by champion ID, champion alias/name, and item ID.
- Support local download mode and remote asset mode.
- Provide release validation for all champion ability text and Summoner's Rift item rendering.

### AssetResolver

- Resolve CommunityDragon `/lol-game-data/assets/...` paths to local files or remote URLs.
- Keep asset URL/path construction in one place.

### TooltipFormatter

- Convert Riot/CommunityDragon HTML-like tooltip markup into Qt-renderable rich text.
- Strip unsupported tags safely.
- Provide readable fallbacks when placeholders cannot be resolved.

### MatchStateReducer

- Merge LCU, live-client, and static data into a stable `MatchState` model.
- Preserve last-known good data when one source temporarily fails.
- Build graph samples from visible item inventories and static item prices.

### MusicLibrary

- Own the SQLite music library (`music.db` beside the app), seeded from a packaged copy on first run.
- Apply additive, idempotent schema migrations; open with WAL and a busy timeout so the external Twitch vote
  writer never blocks playback.
- Tolerate a missing `votes` table and an unreadable database: report an empty library instead of raising.
- Read songs, sessions, play history and votes; record plays; start new stream sessions.

### PlaybackEngine

- Own two `QMediaPlayer` outputs: the stream output that OBS captures and an optional producer monitor.
- Enforce the "monitor must use a different device than the stream output" rule, with drift correction.
- Provide volume, pause/resume, fade-out (30 steps at 50 ms) and per-track error reporting.
- Contain no widgets, so the music page can be torn off into another window without interrupting audio.

### MediaCatalog

- Fetch and validate the central media manifest (`docs/plans/media-manifest-spec.md`).
- Verify size and SHA-256, download to `.part`, verify, then move atomically; report per-file results.
- Never touch existing library rows: a sync can add tracks but cannot rewrite history or votes.
- Stay inert while `catalog.base_url` is empty.

### TelestratorRelay

- Own one room's layers and peers: validate every stroke message, cap layers/listeners, fan snapshots out
  to viewers, and clear a commentator's layer on disconnect.
- Serve `/overlay`, `/control`, `/health` and `/ws`; run embedded (loopback, in-app) or standalone under
  systemd behind Apache. Same module in both places.
- Require a room key when configured, and never log it.

### GameActivityTracker

- Convert polled `MatchState` snapshots into exactly one `GAME_STARTED` / `GAME_ENDED` transition.
- Apply the configurable grace period so loading screens, reconnects and spectator lag do not flip pages.
- Ignore debug-simulation state.


## Data Model Sketch

```python
class MatchState:
    phase: str
    game_time_seconds: float | None
    blue_team: TeamState
    red_team: TeamState
    item_value_samples: list[ItemValueSample]

class TeamState:
    side: Literal["blue", "red"]
    display_name: str
    players: list[PlayerState]

class PlayerState:
    display_name: str
    champion_id: int | None
    champion_name: str | None
    champion_icon: str | None
    abilities: list[AbilityState]
    items: list[ItemState]
    item_value: int

class AbilityState:
    slot: Literal["P", "Q", "W", "E", "R"]
    name: str
    icon: str | None
    short_description: str | None
    full_description: str | None
    cooldown: str | None
    cost: str | None
    range: str | None

class ItemState:
    item_id: int
    name: str
    icon: str | None
    description: str | None
    total_cost: int | None

class ItemValueSample:
    game_time_seconds: float
    blue_total: int
    red_total: int
    player_values: dict[str, int]
```

## Configuration

Config should be stored in the user config directory, not beside the exe.

Initial settings:

```json
{
  "assets": {
    "mode": "local",
    "source": "communitydragon",
    "version": "latest"
  },
  "polling": {
    "live_client_seconds": 2,
    "lcu_seconds": 3,
    "item_value_sample_seconds": 5
  },
  "ui": {
    "theme": "dark",
    "hover_to_describe": false
  },
  "music": {
    "volume": 65,
    "monitor_enabled": false,
    "stream_device_id": "",
    "overlay_enabled": true,
    "in_match_strip": true,
    "media_dir": "",
    "detached": false,
    "detached_geometry": null,
    "auto_start_on_game_end": false,
    "auto_start_delay_seconds": 60
  },
  "focus": {
    "show_music_when_idle": true,
    "raise_music_when_idle": true,
    "show_match_in_game": true,
    "raise_match_in_game": true,
    "idle_return_delay_seconds": 8
  },
  "catalog": {
    "base_url": "",
    "manifest": "manifest.json",
    "auto_check": false
  },
  "telestrator": {
    "caster_id": "caster1",
    "relay_url": "wss://lca.budaslounge.com/telestrator/ws",
    "room_key": "",
    "port": 8765,
    "public_url": "https://lca.budaslounge.com/telestrator",
    "attach_title": "",
    "top_inset": 40,
    "stream_aspect": 1.7777777777777777,
    "overlay_enabled": true
  }
}
```

## Packaging

Use PyInstaller for a Windows executable.

Packaging requirements:

- Bundle Python app code and Qt dependencies.
- Keep static cache/config/logs in app data outside the executable.
- Provide a console-free app build for normal distribution.
- Provide a debug build or log file for troubleshooting.

## Risks

- LCU endpoints can change between patches.
- Live Client Data API availability and field shape should be validated while spectating custom games.
- Exact team/player gold is unavailable, so item value must be clearly labeled.
- Riot tooltip markup can include unresolved placeholders that need graceful formatting.
- Some Riot formulas depend on runtime-only state such as stacks, current targets, or champion-specific counters. Static validation treats visible placeholder fallbacks as warnings unless strict mode is requested.
- PyInstaller plus PySide6 requires packaging validation early.
- QtMultimedia (and its FFmpeg backend) must survive PyInstaller packaging; a build that silently drops the multimedia plugin ships an app with dead audio. Validate by playing a track from the built exe, not just from source.
- The break-music library is ~537 MB (24 MP3 + 5 WAV) and is never distributed with the app; a cold install has no audio until the media server is available.
- Auto-focus can be disruptive if it raises the window during a live cast, so raising is independently toggleable per direction and driven by state transitions rather than every poll.
- Detached pages must keep their styling and audio: the theme is applied at application level and the playback engine lives outside the page.

## First Technical Spike

Validate `/liveclientdata/allgamedata` during a spectated custom game and capture sample payloads for:

- Player names.
- Team assignment.
- Champion names/IDs or aliases.
- Item IDs.
- Game time.
- Score fields.
- Event data.

The result of this spike determines how much pre-game LCU data must be retained and merged into in-game state.
