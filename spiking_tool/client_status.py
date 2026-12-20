"""How a client's status reports turn into its port, match and displayed status.

The controller uses this for its client table and the server uses it for the fleet
automation, so both read a client's reports the same way. No Qt and no I/O in here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from spiking_tool.match import MatchDetails
from spiking_tool.ports import format_client_status

PENDING_STATUS = "Pending..."

_REJOIN_COPYABLE_STATUSES = frozenset(
    {
        "Rejoining session",
        "Awaiting rejoin prompt",
        "Awaiting connection",
    }
)

_STATUSES_WITHOUT_A_MATCH = frozenset(
    {
        PENDING_STATUS,
        "Searching the seas",
        "Leaving Game",
        "Ready",
        "Starting Game",
        "Waiting for start screen",
        "Selecting gamemode",
        "Selecting ship",
        "Confirming crew",
    }
)


@dataclass
class StatusTrack:
    """What is known about one client from its reports. The controller's ``Client`` has the same four fields."""

    status: str = PENDING_STATUS
    port: Optional[str] = None
    match: Optional[MatchDetails] = None
    last_match: Optional[MatchDetails] = None


def _is_waiting_to_load(status: str) -> bool:
    return status == "Waiting to load" or status.endswith(" - Waiting to load")


def _is_loading_or_loaded(status: str) -> bool:
    return status.startswith("Loading") or " - Loading" in status or status.startswith("Loaded") or " - Loaded" in status


def status_keeps_match_copyable(status: Any, match: Any) -> bool:
    if match is not None or isinstance(status, int):
        return True
    if isinstance(status, str):
        return status in _REJOIN_COPYABLE_STATUSES or status.startswith("Rejoining ") or _is_loading_or_loaded(status) or _is_waiting_to_load(status)
    return False


def status_clears_all_match_state(status: Any) -> bool:
    return isinstance(status, str) and (status in _STATUSES_WITHOUT_A_MATCH or _is_waiting_to_load(status))


def status_clears_stale_port(status: Any) -> bool:
    return isinstance(status, str) and _is_loading_or_loaded(status)


def status_confirms_port(status: Any, match: Any) -> bool:
    return match is not None or isinstance(status, int)


def is_ready(status: Any) -> bool:
    """True when the client sits in the lobby waiting to be told to sail."""
    text = str(status)
    return text == "Ready" or text.endswith(" - Ready")


def clear_match(track: Any) -> None:
    """Forget the client's server, as after a reset."""
    track.port = None
    track.match = None
    track.last_match = None


def apply_status(
    track: Any,
    status: Any,
    match: Any = None,
    *,
    in_selected_region: Optional[Callable[[MatchDetails], bool]] = None,
) -> str:
    """Update ``track`` from one report and return the status text to show.

    ``status`` is what the client sent: a text, or the management port as an int when it joined
    a server (then ``match`` carries the server's addresses). ``in_selected_region`` lets the
    controller mark a match outside the chosen region; the server leaves it out.
    """
    if status_clears_all_match_state(status):
        clear_match(track)
    elif status_clears_stale_port(status):
        track.port = None
        track.last_match = None

    if match is not None:
        track.match = match if isinstance(match, MatchDetails) else MatchDetails.from_payload(match)
        track.last_match = track.match
    elif status_keeps_match_copyable(status, match):
        if track.match is None and track.last_match is not None and track.port is not None:
            track.match = track.last_match
    else:
        track.match = None

    display_status, port = format_client_status(status, track.port, current_status=track.status)
    if status_confirms_port(status, match) and port is not None:
        track.port = port

    match_for_region = track.match or track.last_match
    if port is not None and in_selected_region is not None and match_for_region is not None and not in_selected_region(match_for_region):
        display_status = f"{port} - wrong region" if isinstance(status, int) else f"{port} - {display_status}"

    track.status = display_status
    return display_status
