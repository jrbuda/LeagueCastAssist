"""Wire protocol for the shared telestrator.

Everything a client can send is validated here before it reaches the hub, so a
malformed or hostile peer can only ever be ignored -- never corrupt shared
state or exhaust memory. The limits are deliberately generous enough for a
real drawing (one stroke per mouse-drag sample) and small enough that a single
message cannot blow past a few megabytes.

Coordinates are always normalised to a fixed drawing canvas (1920x1080 by
convention, but carried per layer) so every viewer can rescale them to its own
window without knowing anything about the caster's screen.
"""

from __future__ import annotations

import math
import re
from typing import Any

DEFAULT_WIDTH = 1920
DEFAULT_HEIGHT = 1080
API_VERSION = 1

# Room codes are chosen by whoever hosts the cast, so they must be easy to read
# aloud and impossible to confuse: lower-case, digits, dash and underscore.
MIN_ROOM_CODE = 3
MAX_ROOM_CODE = 32

MAX_STROKES = 500
MAX_POINTS_PER_STROKE = 16000
MAX_TOTAL_POINTS = 100_000
MAX_LINE_WIDTH = 50
MAX_COORDINATE = 10_000
MAX_CANVAS = 8192
MAX_MESSAGE_BYTES = 2 * 1024 * 1024

# Room chat is deliberately small: a line a producer can read at a glance while
# watching the game, not a Discord replacement. The relay keeps only the last
# few room-wide messages for somebody who joins late.
MAX_CHAT_LENGTH = 500
MAX_CHAT_HISTORY = 50
# For how many messages the room remembers who got and saw them.
MAX_RECEIPTS = 200

# How many commentator layers and passive viewers a single room will hold.
MAX_LAYERS = 16
MAX_LISTENERS = 64
# A cast usually has one producer and maybe a co-producer; a handful is plenty.
MAX_PRODUCERS = 8
# One relay hosts many rooms; these bound what an anonymous public host can
# cost us. An idle room is evicted rather than accumulating forever.
MAX_ROOMS = 64
ROOM_IDLE_SECONDS = 3600.0
MAX_CONNECTIONS_PER_IP = 12
# A room code is what lets somebody in, so nobody may try many: this many different
# codes and passwords from one address in ten minutes. Trying the same one again is free.
MAX_ROOMS_TRIED_PER_IP = 10
ROOMS_TRIED_SECONDS = 600.0
MAX_MESSAGES_PER_SECOND = 120
MAX_PASSWORD_LENGTH = 64

# The producer's match data, for casters who do not spectate the game themselves.
MATCH_MIN_SECONDS = 0.5  # sent more often than this, it is dropped
MATCH_STALE_SECONDS = 15.0  # after this long without news, somebody else may share
MAX_MATCH_VALUES = 20_000
MAX_MATCH_TEXT = 200

NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
COLOUR_RE = re.compile(r"#[0-9a-fA-F]{6}")
ROOM_RE = re.compile(r"[a-z0-9_-]{3,32}")
# One running LCA. Its connections share it, so that the room knows they are one person.
PERSON_RE = re.compile(r"[A-Za-z0-9]{8,64}")

ROLES = ("caster", "viewer", "control")


def valid_strokes(strokes: Any) -> bool:
    """Return whether ``strokes`` is a well-formed, bounded stroke list."""
    if not isinstance(strokes, list) or len(strokes) > MAX_STROKES:
        return False

    total_points = 0

    for stroke in strokes:
        if not isinstance(stroke, dict):
            return False

        colour = stroke.get("colour")
        width = stroke.get("width")
        points = stroke.get("points")

        if not isinstance(colour, str) or not COLOUR_RE.fullmatch(colour):
            return False

        # bool is an int subclass, so reject it explicitly.
        if isinstance(width, bool) or not isinstance(width, int | float):
            return False

        if not 1 <= width <= MAX_LINE_WIDTH:
            return False

        if not isinstance(points, list):
            return False

        if not 2 <= len(points) <= MAX_POINTS_PER_STROKE:
            return False

        if len(points) % 2:
            return False

        total_points += len(points)

        if total_points > MAX_TOTAL_POINTS:
            return False

        for value in points:
            if isinstance(value, bool) or not isinstance(value, int | float):
                return False

            if not math.isfinite(value) or abs(value) > MAX_COORDINATE:
                return False

    return True


def valid_canvas(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_CANVAS


def valid_name(value: Any) -> bool:
    return isinstance(value, str) and bool(NAME_RE.fullmatch(value))


def valid_person(value: Any) -> bool:
    return isinstance(value, str) and bool(PERSON_RE.fullmatch(value))


def valid_room(value: Any) -> bool:
    return isinstance(value, str) and bool(ROOM_RE.fullmatch(value))


def normalise_room(raw: Any) -> str | None:
    """Turn what a human typed into a room code, or ``None`` if unusable.

    Only capitalisation is forgiven: "Friday-Night" and "friday-night" are the
    same room because nobody knows which letters are upper case when a code is
    read out loud. Nothing else is rewritten -- turning "friday night" into
    "friday-night" would silently put somebody in a room they did not type.
    """
    if not isinstance(raw, str):
        return None

    code = raw.strip().casefold()
    if not MIN_ROOM_CODE <= len(code) <= MAX_ROOM_CODE:
        return None
    return code if ROOM_RE.fullmatch(code) else None


def valid_password(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= MAX_PASSWORD_LENGTH


def normalise_chat_text(value: Any) -> str | None:
    """Clean a message for display, or ``None`` when it is not a usable line.

    Line breaks are kept (a producer may send a two-line call), but other
    control characters are stripped: they would break a Qt label or a browser
    text node without ever being visible. The relay never interprets the text,
    so there is no markup or command language to escape.
    """
    if not isinstance(value, str):
        return None

    cleaned = value.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = "".join(
        character
        for character in cleaned
        if character == "\n" or (character.isprintable() and character != "\x7f")
    ).strip()

    if not 1 <= len(cleaned) <= MAX_CHAT_LENGTH:
        return None
    return cleaned


def normalise_chat_target(value: Any) -> str | None:
    """Return ``""`` for the whole room, a valid peer name, or ``None``."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name:
        return ""
    return name if valid_name(name) else None


def parse_state(data: dict[str, Any]) -> dict[str, Any] | None:
    """Validate a ``state`` message from a caster; ``None`` means ignore it."""
    width = data.get("width")
    height = data.get("height")
    strokes = data.get("strokes")

    if not valid_canvas(width) or not valid_canvas(height):
        return None

    if not valid_strokes(strokes):
        return None

    return {"width": width, "height": height, "strokes": strokes}


def new_layer() -> dict[str, Any]:
    return {
        "width": DEFAULT_WIDTH,
        "height": DEFAULT_HEIGHT,
        "strokes": [],
        "visible": True,
        "generation": 0,
    }


def clean_match(value: Any) -> dict[str, Any] | None:
    """The game client's data as another person sent it, or ``None`` if it is not that.

    It ends up in the labels of somebody else's app, where ``<`` could start a picture
    from a foreign address. So text loses its angle brackets, and everything has a limit.
    """
    if not isinstance(value, dict):
        return None
    game, players = value.get("gameData"), value.get("allPlayers")
    if not isinstance(game, dict) or not isinstance(players, list) or len(players) > 20:
        return None
    seconds = game.get("gameTime")
    if isinstance(seconds, bool) or not isinstance(seconds, int | float):
        return None
    if not 0 <= seconds < 86_400:  # also false for NaN
        return None

    left = MAX_MATCH_VALUES

    def clean(item: Any, depth: int) -> Any:
        nonlocal left
        left -= 1
        if left < 0 or depth > 8:
            raise ValueError
        if isinstance(item, str):
            return _plain(item)
        if item is None or isinstance(item, bool):
            return item
        if isinstance(item, int | float):
            if not math.isfinite(item) or abs(item) > 1e12:
                raise ValueError
            return item
        if isinstance(item, list):
            return [clean(part, depth + 1) for part in item]
        if isinstance(item, dict):
            return {_plain(str(key)): clean(part, depth + 1) for key, part in item.items()}
        raise ValueError

    try:
        # Not activePlayer: that is only there for somebody who plays.
        cleaned = {"gameData": clean(game, 1), "allPlayers": clean(players, 1)}
        events = value.get("events")
        cleaned["events"] = clean(events, 1) if isinstance(events, dict) else {}
    except (ValueError, OverflowError):
        return None
    return cleaned


def clean_team_names(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {
        side: _plain(value[side])[:60]
        for side in ("blue", "red")
        if isinstance(value.get(side), str) and value[side].strip()
    }


def clean_age(value: Any) -> float:
    """How many seconds old the match data was when it was sent."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value) if 0 <= value <= 60 else 0.0


def _plain(text: str) -> str:
    return text[:MAX_MATCH_TEXT].replace("<", "").replace(">", "")
