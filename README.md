# LeagueCastAssist

Native desktop companion app for League of Legends custom-game casters.

Which tabs you see depends on your role, caster or producer:

- **Match**: the team-vs-team champion, ability, item and item-value view.
- **Music**: the break-music producer, with weighted no-repeat playback, an OBS "Now Playing" window and a
  one-tap library.
- **Telestrator**: drawing on the picture, shared between casters. The producer's match goes to the casters'
  Match tab through the same room, so they do not have to spectate.
- **Control**: for producers, after signing in with Discord. Claim a Twitch channel and run the VoiceBots,
  the viewer overlay, autostreams, the three-lane view and the nodes. See the [producer guide](docs/PRODUCER_GUIDE.md).

Tabs can be torn off into their own window by dragging them, and the app follows the game automatically:
match data in game, music when idle.

See `DESIGN.md` for the current product and architecture direction. How LCA works together with the
VoiceBots, the overlay and LeagueStream is in the [integration contract](docs/integration/CONTRACT.md), and
the server that signs producers in is described in [server/hub](server/hub/README.md).

LeagueCastAssist is not endorsed by Riot Games and does not reflect the views or opinions of Riot Games or anyone officially involved in producing or managing Riot Games properties. Riot Games and League of Legends are trademarks or registered trademarks of Riot Games, Inc.

## Music library

Audio is never bundled with the app. Tracks and artwork live in the media folder beside the app:

```
assets/media/music/<track>.mp3      (or .wav)
assets/media/artwork/<album>.jpg
music.db                            seeded on first run; holds songs, sessions, play history, votes
```

- `Settings → Music` shows the media folder; `Settings → Music library` will point at the central library
  once it exists (the client-side sync is implemented and currently inert).
- Playback follows the existing producer rules: vote-weighted shuffle with a hard floor of five intervening
  songs, manual-only tracks for specials, and a fade-out for End Break.
- **Stream only** (button on the Music page; the same switch is in Settings → Music) is the single
  audio-routing control. **On**, the music goes only to a virtual audio device that OBS captures and you hear
  nothing; **Off**, it also plays through your default output while still reaching OBS. The output list
  marks virtual endpoints (VB-Cable, Voicemod, NVIDIA Broadcast, Steam Streaming) and the app selects one
  automatically. In OBS add **Audio Output Capture** and pick the matching device; that is a one-time scene
  setup.
  When no virtual device exists, a **Get a virtual device ›** link appears next to the button: it explains
  the requirement, opens the free VB-Cable page, and has a **Re-check** button that re-scans without
  restarting the app. Peripherals plugged in later are detected automatically.
- **OBS "Now Playing" window** — a 500×200 capture surface that exists for the whole app session, even when
  no track is playing (it shows "Waiting for music"). It has no close button and ignores close attempts, so
  an OBS Window Capture source keeps its target; hiding it from Settings asks first, and re-enabling reuses
  the same window title so OBS reconnects on its own.
- **Volume, curves and fades** — the slider is a gain control, not raw amplitude: pick between four curves in
  `Settings → Music` (`Natural` by default; `linear` reproduces the old feel) so the first few percent no longer
  jump. Pause, resume and track changes fade in/out over 200 ms by default, and volume changes de-click with a
  100 ms ramp. Both can be switched off.
- **One-tap tracks continue into the shuffle** — by default a manual track (Silver Scrapes, Echoes, Worlds)
  hands over to the weighted shuffle when it ends; turn it off in `Settings → Music` to stop and clear instead.
- **Music library syncs from the server** — `lca.budaslounge.com` publishes a manifest; the app checks it on
  launch (deferred while a game is running) and downloads only what changed, verified by sha256. Tracks
  removed from the server are quarantined to `assets/media/_orphaned` and disabled, never deleted. Force a
  check with **Settings → Music library → Sync now**.
- `Settings → Auto-switch` controls the automatic page switching (show/raise per direction, grace period, and an
  optional "start music N seconds after a game ends").

## Shared drawing

The **Telestrator** page is the cast's shared drawing room: commentators draw over their own video, the
strokes are merged centrally, and one transparent browser page composites every commentator for OBS.

- **Two roles, two screens.** *I'm drawing* is a code box and one big **Start drawing** button; *I'm
  producing* holds the OBS/control links and the commentator list. Everything a commentator should never
  touch (display name, window list, relay host/port) is folded behind one **Advanced** toggle.
- **Commentators** open the drawing overlay from the Telestrator page, pick the window to draw on (the
  Discord stream popout), and draw with pen, three colours, three brush sizes, an eraser and undo. The
  overlay follows that window, stays out of the way when it is not focused, and has an **Interact** mode
  that makes it click-through so the commentator can still use the app underneath. **Ctrl+Alt+D** toggles
  drawing and click-through globally, so Interact mode can always be undone even while the game has focus.
- **The producer** sees every commentator's layer in the app (or in the browser control page) with
  per-layer **Hide**/**Clear**/**Remove** and a global **Clear all**. A commentator that drops off keeps
  its drawing for 90 seconds so a Wi-Fi blip does not wipe it; if it does not come back, the entry
  removes itself. **Stop drawing** removes your own entry immediately, so a producer who is also drawing
  never leaves a ghost row behind. A room with no drawing input for an hour is released, so pauses
  between matches do not lose it.
- **One code, one room.** Whoever hosts picks the room code (type `friday-night`, or press **New code**)
  and everyone else types the same one. Capitalisation is the only thing forgiven (`Friday-Night` is the
  same room); nothing else is rewritten, so a typo cannot land you somewhere you did not type. The relay
  keeps every code a separate room, so two casts can share the server without seeing each other.
- **Optional password.** Set one when you open the room and hand it out with the code; anyone without it
  cannot join. The public `/health` endpoint reports counts only, never room codes or display names.
- **Display name.** Type one and it is saved on that machine; leave it blank and the relay numbers you
  (`caster1`, `caster2`, …). A name already in use is refused rather than taken over, so nobody can boot
  a commentator off air by copying their name.
- **OBS** adds one Browser Source pointing at `/overlay` with the room code. It is 1920x1080, transparent,
  and needs no CSS or green screen.
- **Hosted only.** The app always talks to the shared relay at
  `wss://lca.budaslounge.com/telestrator/ws`. There is nothing to run or configure: a room is a code,
  and a code only works if everyone reaches the same relay.
- Server code and operations: `server/telestrator/README.md`.

## Development

Requirements:

- Python 3.11+
- Windows for League Client integration testing

Create a virtual environment and install the project:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .[dev]
```

Run the app:

```powershell
league-cast-assist
```

Run tests:

```powershell
ruff check .
python -m pytest
```

Validate cached static-data rendering before a release:

```powershell
python -m league_cast_assist.tools.validate_static_data
```

The validator scans all champions, all abilities, and currently filtered Summoner's Rift item data. It exits non-zero for release-blocking errors such as empty tooltips, unresolved raw Riot markup, malformed rich text, or duplicate/overlapping ability text inside a champion kit. Visible `?` values are warnings by default because some Riot formulas depend on runtime stacks or current game state. Use `--strict-placeholders` to make those warnings fail the command while working down the backlog.

Audit rendered champion ability text for exact and near-duplicate skills:

```powershell
python -m league_cast_assist.tools.audit_ability_text
```

Audit selected item descriptions against available Riot item tooltip candidates:

```powershell
python -m league_cast_assist.tools.audit_item_text
```

Build a single-file Windows executable:

```powershell
python -m pip install -e .[dev,packaging]
.\build.ps1
```

Use `.\build.ps1 -DebugBuild` if you need a console window while troubleshooting local Riot API or asset-cache issues.
When `Download assets locally` is enabled, downloaded CommunityDragon data and images are stored in an `assets` folder beside the running executable.

## Troubleshooting

### "Could not create temporary directory!" when starting the exe

`LeagueCastAssist.exe` is a single-file (PyInstaller *onefile*) build: before any app code runs, the
bootloader unpacks Python, Qt and the FFmpeg backend into `%TEMP%\_MEI<pid>`. If that folder cannot be
created — `%TEMP%` missing, on a full disk, redirected by policy, or blocked by security software — the
bootloader shows this dialog and nothing in the app can catch it, because Python has not started yet.

Try, in order:

1. Run the exe from a normal folder on the system drive (e.g. `%USERPROFILE%\Downloads`), not from a
   network path or a secondary drive.
2. Point the temp variables at a writable folder for one launch:
   `set TMP=%LOCALAPPDATA%\LcaTemp && set TEMP=%LOCALAPPDATA%\LcaTemp && LeagueCastAssist.exe`
3. Add the app folder (or `LeagueCastAssist.exe`) to your antivirus exclusions, and clear stale
   `%TEMP%\_MEI*` folders left behind by killed runs. Only do this after verifying the file's
   SHA-256 against the release sidecar; never disable real-time protection. If Defender flags a
   verified release, report it to Microsoft as a false positive instead.

## Updates and Releases

Packaged Windows builds check GitHub Releases for newer versions at startup. Users can also run `File > Check for Updates`. The updater compares the local `league_cast_assist.__version__` value against the latest GitHub release tag, downloads the release exe asset, verifies the SHA-256 checksum when GitHub or the release asset provides one, and swaps the exe after the app exits.

Windows release signing requirements, status, and the false-positive response procedure are
documented in [Windows release trust](docs/windows-release-trust.md).

Release process:

1. Update the version in `pyproject.toml` and `src/league_cast_assist/__init__.py`.
2. Run `ruff check .` and `python -m pytest`.
3. Tag the release as `vX.Y.Z` and push the tag.
4. The `Release` GitHub Actions workflow builds `dist/LeagueCastAssist.exe`, publishes it to GitHub Releases, and uploads `LeagueCastAssist.exe.sha256` for updater verification.

## Data Notes

- CS is read from Live Client Data API `allPlayers[].scores.creepScore`. In spectator mode this is the closest official local value currently exposed to the app. It can lag or disagree slightly with the in-game scoreboard during live updates, especially around jungle camps, pets/summons, scoreboard refresh timing, or replay/spectator delay. The unsupported spectator `activePlayer` endpoint does not provide a better direct CS value.
- Exact player gold is not exposed to spectators. Graphs labeled `Item Value` use visible inventory item total values, not live gold.
- `Player Value` graph mode supports selecting multiple player cards or checkboxes to compare visible item value over time.
- Objective graph mode is hidden from normal use because current spectator APIs can omit epic monster events. It can be enabled from `File > Debug > Show Objectives Graph` while testing Riot event payloads.
