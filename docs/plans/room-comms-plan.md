# Room Messaging (Caster Comms) — Design & Status

| Field | Value |
|---|---|
| Document Type | Feature plan + implementation notes |
| Status | **Implemented** — automated QA green; on-air/manual QA pending |
| Target | Next release after `0.8.0` |
| Ask | “Sometimes prod or another caster wants to tell someone else some info without talking on stream. Make it easier to read than Discord.” |

## 1. What shipped

| Piece | Where | State |
|---|---|---|
| Validated chat frames + limits | `telestrator/protocol.py` | done |
| Per-room message routing, direct messages, replay history, presence | `telestrator/hub.py` | done |
| Relay support for caster/producer chat | `telestrator/server.py` | done |
| Chat send/receive + presence on both clients | `telestrator/client.py` | done |
| Slide-out feed, composer and recipient picker | `ui/comms.py` (`CommsPanel`) | done |
| Detached always-on-top conversation window | `ui/comms.py` (`CommsWindow`) | done |
| Discord-style corner card, capture-safe | `ui/comms.py` (`MessagePopup`) | done |
| Messages tab, live display switch, Preview | `ui/telestrator_page.py` | done |
| Overlay **Messages** toolbar button + `Ctrl+Alt+M` | `ui/telestrator_overlay.py` | done |
| Browser co-producer chat | `telestrator/pages/control.html` | done |
| Settings → Telestrator | `ui/settings_dialog.py` | done |
| Tests | `tests/test_telestrator.py`, `tests/test_comms.py` | done |

## 2. The four notification styles

Every participant chooses their own style on their own PC. It is a local
reading preference, not a room-wide setting.

| Style | What happens | Best for |
|---|---|---|
| **Corner popup** (default) | A short card in a chosen corner of the window being watched. Fades after a few seconds; hovering keeps it up; click to reply. | A commentator in-game who wants Discord-like interruptions without leaving the game. |
| **Detached window** | A small always-on-top conversation window with history and a reply box. Opens without stealing keyboard focus; click it to type. | A producer on a second monitor who wants the whole conversation visible. |
| **Corner + window** | Both of the above. | A producer who wants the glanceable card and the history. |
| **Panel only** | No popup; messages collect in the Messages tab (and the overlay's Messages panel) with an unread count. | Someone who does not want anything over the game. |

The switch lives in **Settings → Telestrator → Incoming messages**, and the
**Messages** tab in the Telestrator page has the same switch plus a **Preview**
button, so a producer can compare styles live before a cast.

## 3. How it works

### The room is still the room

Messages ride the existing telestrator relay and room code. There is no second
server, account, friend list or Discord dependency: joining the drawing room is
also joining its conversation. A producer who never draws still gets a room
link when they press **Join room**.

### Who can see a message

- **Casters and producers** send and receive.
- **Passive OBS viewers are excluded on purpose.** A private prod note must not
  land in the browser source that is feeding the stream.
- A **room-wide** message goes to every caster/producer and is kept in a short
  replay history (last 50) for somebody who joins or reconnects.
- A **direct** message goes to the named peer and back to the sender only. It is
  deliberately *not* replayed to later joiners.

### One conversation, several surfaces

`RoomChat` (`ui/room_chat.py`) is the conversation of this LCA. The Telestrator page owns it and feeds it
from its room link. The Messages tab, the message window, the popup and the toolbar's unread count only show
it, so they cannot disagree.

### Identity

One person is one name. Each LCA makes up an id when it starts (`person`) and gives it to both of its
connections: the room link, which carries messages, and the drawing connection, which carries only
drawings. The room gives both the same name, so a caster is listed once, as a caster, whether they draw
or not. Without a name they become `caster1`, `caster2`, …; a producer becomes `producer`, `producer2`, ….
A name that somebody else has is numbered (`Ann2`). The id is never shown to others. A connection without
one is refused.

### Sent, delivered, seen

Under your own messages LCA shows how far they got:

- nothing: the room has it.
- **Delivered**: the other person's LCA has it.
- **Seen**: somebody looked. The conversation was open in the window in front, or the pointer was on the
  popup or the conversation. A popup that came and went unnoticed stays "delivered".

A message to everyone names who saw it, then says "Seen by everyone". Only the sender is told. The room
keeps this for the last 200 messages, without their text, and catches up after a lost connection.

### Privacy from the stream

The corner card uses the Windows `SetWindowDisplayAffinity` /
`WDA_EXCLUDEFROMCAPTURE` flag by default. It stays visible on the monitor but is
excluded from OBS, Game Capture and normal display captures. The checkbox can be
turned off deliberately if messages are ever wanted on stream.

## 4. Screenshots

| View | File |
|---|---|
| Detached conversation window | `docs/plans/images/qa-room-comms-window.png` |
| App **Messages** tab | `docs/plans/images/qa-room-comms-page.png` |
| Plain feed (500×560) | `docs/plans/images/qa-room-comms-panel.png` |
| Corner card | `docs/plans/images/qa-room-comms-popup.png` |
| Settings | `docs/plans/images/qa-room-comms-settings.png` |

## 5. Automated QA

| Check | Covered |
|---|---|
| Chat text cleaning, length and target validation | yes |
| Room-wide routing, direct routing, sender echo | yes |
| Direct messages absent from replay history | yes |
| Replay history on join | yes |
| Presence lists casters/producers, not viewers | yes |
| Duplicate producer names numbered | yes |
| A caster who also draws is listed once, under one name | yes |
| Delivered and seen: only the sender hears it, private stays private | yes |
| Blank-name reconnects keep the assigned name | yes |
| Panel dedupe, recipient list, Enter-to-send | yes |
| Corner placement for all four corners | yes |
| Display mode persistence and live switch | yes |
| Control page offers chat | yes |
| OBS browser source never receives chat | by design (viewer role skipped) |

## 6. Manual QA still needed

- [ ] Corner card on a real League window and Discord popout: position, DPI scaling, fade, hover.
- [ ] Confirm the card is absent from OBS while `Keep message popups out of OBS` is on.
- [ ] Send from producer → caster, caster → producer, caster → caster, and direct to one person.
- [ ] Two producers with blank names: `producer`, `producer2`; they can direct-message each other.
- [ ] Detached window on a second monitor: always-on-top, does not steal focus when auto-opened.
- [ ] `Ctrl+Alt+M` and the toolbar **Messages** button over a fullscreen game.
- [ ] Kill Wi-Fi mid-cast → reconnect keeps the same identity and replays the last room-wide messages.
- [ ] Browser control page chat while the desktop app is also connected.
- [ ] Leave the room: message history and unread badge clear; rejoin starts clean (then history replays).

## 7. Deliberately out of scope (for now)

- Attachments, images, reactions, threads or mentions. This is a one-line prod
  note, not a Discord replacement.
- Sound/notification badges on the taskbar.
- Encryption beyond the room password and TLS to the hosted relay.
- Persisting chat to disk. Like drawings, the conversation is in-memory and
  disappears with the relay process; only the short replay buffer exists.
