from __future__ import annotations

import pytest

from league_cast_assist.ui.telestrator_overlay import select_window
from league_cast_assist.ui.telestrator_page import order_windows


def test_league_windows_are_listed_first() -> None:
    titles = [
        "Discord Stream",
        "Visual Studio Code",
        "League of Legends (TM) Client",
        "Notepad",
    ]

    assert order_windows(titles) == [
        "League of Legends (TM) Client",
        "Discord Stream",
        "Notepad",
        "Visual Studio Code",
    ]


def test_order_is_case_insensitive_and_stable_for_ties() -> None:
    titles = ["LEAGUE client", "discord — stream", "Zed", "alpha"]

    ordered = order_windows(titles)

    assert ordered[0] == "LEAGUE client"
    assert ordered[1] == "discord — stream"
    assert ordered[2:] == ["alpha", "Zed"]


WINDOWS = [
    (11, "League of Legends"),
    (22, "League of Legends (TM) Client"),
    (33, "Discord"),
]


def test_handle_wins_over_a_shared_title_prefix() -> None:
    """The reported bug: 'League of Legends' is a prefix of the client window."""
    assert select_window(WINDOWS, "League of Legends") == (11, "League of Legends")
    assert select_window(WINDOWS, "League of Legends", 22) == (
        22,
        "League of Legends (TM) Client",
    )


def test_exact_title_beats_a_substring_match() -> None:
    assert select_window(WINDOWS, "league of legends")[0] == 11


def test_a_unique_substring_still_works() -> None:
    assert select_window(WINDOWS, "discord") == (33, "Discord")


def test_an_ambiguous_substring_is_refused() -> None:
    with pytest.raises(RuntimeError, match="2 windows match"):
        select_window(WINDOWS, "league")


def test_a_missing_window_is_reported_clearly() -> None:
    with pytest.raises(RuntimeError, match="any more"):
        select_window(WINDOWS, "Notepad")


def test_a_stale_handle_falls_back_to_the_title() -> None:
    assert select_window(WINDOWS, "Discord", 999) == (33, "Discord")
