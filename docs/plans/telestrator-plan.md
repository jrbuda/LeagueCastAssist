# Shared Drawing (Telestrator) — Integration Plan & Status

| Field | Value |
|---|---|
| Document Type | Implementation plan + production-readiness backlog |
| Status | **Integrated and deployed** — manual QA in Discord/OBS pending |
| Origin | `RemoteTelestrator.zip` (Tkinter overlay + aiohttp relay), handed over 2026-12-01 |
| Target | `0.8.0` |

## 1. What shipped

| Piece | Where | State |
|---|---|---|
| Wire protocol + validation | `src/league_cast_assist/telestrator/protocol.py` | done |
| Room state machine | `telestrator/hub.py` | done — coalesced broadcast, disconnect linger |
| Room registry | `telestrator/rooms.py` | done — multi-room, caps, idle eviction |
| Relay (HTTP + WS) | `telestrator/server.py` | done — origin guard, per-IP and rate limits |
| Clients | `telestrator/client.py` | done — jittered reconnect, error surfacing, protocol check |
| Pages | `telestrator/pages/{overlay,control}.html` | done — prefix-agnostic, room-aware |
| App tab | `ui/telestrator_page.py` | done — code, relay mode, links, per-layer controls |
| Drawing overlay | `ui/telestrator_overlay.py` | done — PySide6 port of the Tk overlay |
| Room messaging | `ui/comms.py` + hub/client/protocol | done — corner popup, detached window, panel; see `docs/plans/room-comms-plan.md` |
| Hosted relay | `lca-telestrator.service` + Apache `/telestrator` | live |
| Tests | `tests/test_telestrator*.py` | 31 tests |

## 2. Decisions

1. **A room is a code, not an account.** Any 3–32 character code opens its own room; the relay keeps
   one hub per code and evicts empty ones. No registration, no fixed server room.
2. **Only capitalisation is folded.** `Friday-Night` == `friday-night`, but `friday night` is rejected
   rather than rewritten into `friday-night` -- a typo must not silently drop someone into a room whose
   code they did not type.
3. **Hosted only.** The app always talks to the hosted relay; producers run nothing and cannot
   accidentally create a loopback room that excludes everyone else. The relay stays a single module so
   the app and the service cannot drift apart.
4. **The overlay stays a separate window.** It has to sit over Discord's popout, so it cannot live inside
   the app's tab; the tab is the producer's console.
5. **Code + optional password.** Whoever opens the room may set a password; `/health` exposes counts only,
   so the server never advertises which rooms exist. Guests cannot take over a display name.
6. **A room lives on drawing input, not on presence.** An hour without a stroke releases it; a cast that
   sits between matches keeps the same room.

## 3. Production-readiness backlog

### Done in this pass

- [x] Multi-room relay (per-code hubs, isolation, eviction)
- [x] User-chosen room codes; capitalisation folded, nothing else rewritten
- [x] Optional per-room password (sha256 in memory, never logged)
- [x] `/health` reduced to aggregate counts (no room codes, no display names)
- [x] Display names: blank gets `casterN`; a held name is refused, never taken over
- [x] Idle release keyed on drawing input (1 h), not on presence
- [x] Per-room / per-IP / per-connection bounds (rooms, peers, message rate)
- [x] Coalesced 30 Hz broadcast instead of per-message fan-out
- [x] Disconnect linger (90 s) so a blip does not wipe a commentator's drawing
- [x] Cross-origin WebSocket guard (blocks a random page driving a loopback relay)
- [x] Protocol version in `hello`; mismatches logged instead of silently misread
- [x] Relay `error` frames surfaced in the client log
- [x] Jittered reconnect backoff
- [x] Per-room `health` detail for uptime checks

### Still open (priority order)

1. **Host vs participant.** Fixed for outsiders (password + name conflict), but anyone who *is* in the room
   can still open a `control` socket and clear the board. A per-room host token, returned to whoever
   creates the room and required for `clear_all`/`remove`, would close that. Low urgency: it is a
   vandalism risk inside a trusted cast, not an access hole.
2. **Stroke budget feedback.** 500 strokes is not "500 points on one line" -- one stroke is one
   mouse-down-to-up drag, so 500 is several minutes of uninterrupted scribbling; a normal annotation is
   1-5. The overlay now shows the relay's rejection ("too many strokes") in its status line, but it does
   not yet offer the obvious fix: a "clear to continue" prompt or automatic pruning of the oldest strokes.
3. **Delta encoding -- won't do for now.** Full snapshots at 30 Hz are comfortable at 4 commentators,
   which is the operational ceiling. Revisit only if the cast size changes.
4. **Relay restarts -- not a scenario.** The service is expected to stay up for a whole cast; drawings are
   intentionally in-memory and disappear with the process rather than pretending to be durable.
5. **Packaging validation.** `aiohttp` is a new runtime dependency and the pages are new `--add-data`
   entries; a PyInstaller build must be run and the telestrator opened from the built exe (owner: manual
   QA pass).
6. **Settings surface.** The relay URL is a config default only; if a second deployment ever appears,
   expose it in Settings → Telestrator.
7. **Observability.** `/health` covers uptime; a per-room counter of rejected frames would make abusive
   clients visible without reading journals.
8. **Accessibility/i18n.** Not started, consistent with the rest of the app.

### Manual QA checklist (the part code cannot do)

- [ ] Attach the overlay to a real Discord stream popout, windowed and fullscreen
- [ ] Draw with each colour/brush, erase, undo, calibrate a letterboxed stream
- [ ] Interact mode: click through to Discord and back to drawing
- [ ] Two commentators on different machines, same code, both layers visible
- [ ] OBS Browser Source at 1920x1080: transparency, scaling, no cursor
- [ ] Producer Hide / Clear / Remove while a commentator keeps drawing
- [ ] Commentator disconnect (kill Wi-Fi) → drawing persists 90 s → clears
- [ ] Room with a password: wrong/missing password refused, right one joins
- [ ] Blank display name becomes caster1, caster2; duplicate name refused
- [ ] Restart the relay mid-cast → clients reconnect without a manual refresh
- [ ] Multi-monitor and 125%/150% DPI scaling

## 4. Usability pass (2026-12-01)

The page was rebuilt around the two people who actually use it, after looking at it rendered:

| Before | After |
|---|---|
| 4 group boxes, 12 visible controls, two long URLs on screen | code + password + Join, one role tab, one button |
| "Room key", "Capture links", "Drawing surface", "Commentators" | "I'm drawing" / "I'm producing", plain sentences |
| Every window title on the machine in a dropdown | searchable picker, League window pinned to the top |
| Relay port, host-local checkbox, display name all visible | display name promoted to the drawing tab, hosting removed |
| Overlay buttons with no explanation | tooltips on all 12 ("Click through to the app underneath", …) |
| Writing lagged behind the pointer | finished strokes are baked into a pixmap: 7.2 → 0.2 ms per repaint at 200 strokes |
| No way to wipe the board | toolbar **Clear** (Ctrl+Z restores it) |
| **Calibrate** gave no instructions | toolbar says "click the top-left corner, then the bottom-right"; **Auto** resets |

Screenshots: `docs/plans/images/qa-telestrator-{fresh,caster,producer,toolbar}.png`.

### What automated QA covers here

| Check | Automated? |
|---|---|
| Protocol, validation, rooms, passwords, names, eviction | yes — 208 tests |
| Relay end-to-end (caster → relay → viewer → clear) | yes — real sockets against a real server |
| Page logic (normalisation, links, password encoding, avatars) | yes — offscreen Qt |
| Rendering / layout / dark theme | yes — widget screenshots, reviewed by eye |
| Drawing → projection → publish → producer snapshot | yes — synthetic strokes through the real relay |
| Real Discord popout, OBS capture, audio routing, two PCs | no — needs a human |
| A non-technical user's first run | no — needs a person |
