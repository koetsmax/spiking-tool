"""Turn the server's ``hold_state`` snapshot into what the controller shows. No Qt in here."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

ACTION_STOP_HOLD = "stop_hold"
ACTION_CLEAR_ATTENTION = "clear_attention"
ACTION_WAKE = "wake_client"
ACTION_SHUTDOWN = "shutdown_client_pc"
ACTION_FORGET = "forget_hold_pc"

ACTION_LABELS = {
    ACTION_STOP_HOLD: "Stop hold",
    ACTION_CLEAR_ATTENTION: "Clear flag",
    ACTION_WAKE: "Wake",
    ACTION_SHUTDOWN: "Shut down PC",
    ACTION_FORGET: "Forget",
}
ACTION_TOOLTIPS = {
    ACTION_STOP_HOLD: "End this hold now. The bot is told it was stopped by staff.",
    ACTION_CLEAR_ATTENTION: "The problem is fixed: let this PC take holds again.",
    ACTION_WAKE: "Send a Wake-on-LAN packet. A PC woken here is not shut down automatically.",
    ACTION_SHUTDOWN: "Close the game and power this PC off at once.",
    ACTION_FORGET: "Remove this switched-off PC from the list. It returns when it connects again.",
}

STATE_LABELS = {
    "booting": "Booting",
    "ready_for_invite": "Waiting for invite",
    "joining": "Joining",
    "holding": "Holding",
}


@dataclass(frozen=True)
class HoldRow:
    key: str
    name: str
    gamertag: str
    online: bool
    holds_enabled: bool
    state: str
    detail: str = ""
    target: str = ""
    level: str = "idle"  # "idle", "busy", "ok", "warn" or "off"; picks the row colour
    actions: tuple[str, ...] = field(default_factory=tuple)
    hold_id: str = ""


def format_target(hold: dict[str, Any]) -> str:
    target = hold.get("for")
    if isinstance(target, dict):
        if set(target) == {"label"}:
            text = str(target["label"])
        else:
            text = ", ".join(f"{name}: {value}" for name, value in target.items())
    else:
        text = str(target or "")
    owner = hold.get("owner") or ""
    request_id = hold.get("request_id") or ""
    return f"{text}  [{owner} / {request_id}]" if owner or request_id else text


def _since(hold: dict[str, Any]) -> str:
    stamp = hold.get("holding_since") or hold.get("started_at")
    if not isinstance(stamp, str):
        return ""
    try:
        local = datetime.fromisoformat(stamp).astimezone()
    except ValueError:
        return ""
    return local.strftime("%H:%M") if local.date() == datetime.now().astimezone().date() else local.strftime("%d %b %H:%M")


def _clock_time(stamp: Any) -> str:
    try:
        return datetime.fromisoformat(str(stamp)).astimezone().strftime("%H:%M:%S")
    except ValueError:
        return "?"


def build_rows(snapshot: Any) -> list[HoldRow]:
    """One row per hold PC the server knows, online or not."""
    if not isinstance(snapshot, dict):
        return []
    holds_by_client = {hold.get("client_key"): hold for hold in snapshot.get("holds", []) if isinstance(hold, dict)}
    rows: list[HoldRow] = []
    for entry in snapshot.get("pool", []):
        if not isinstance(entry, dict) or not entry.get("key"):
            continue
        key = entry["key"]
        online = bool(entry.get("online"))
        hold: Optional[dict[str, Any]] = holds_by_client.get(key)
        attention = str(entry.get("needs_attention") or "")
        wake = entry.get("wake") if isinstance(entry.get("wake"), dict) else {}
        waking = not online and wake.get("state") in ("held", "sent")
        actions: list[str] = []
        detail, target, hold_id, level = "", "", "", "idle"

        if hold is not None:
            state = STATE_LABELS.get(str(hold.get("state")), str(hold.get("state")))
            since = _since(hold)
            if hold.get("state") == "holding" and since:
                state = f"Holding since {since}"
            elif hold.get("attempt", 1) > 1:
                state = f"{state} (attempt {hold['attempt']})"
            detail = str(hold.get("message") or "")
            target = format_target(hold)
            hold_id = str(hold.get("hold_id") or "")
            level = "ok" if hold.get("state") == "holding" else "busy"
            actions.append(ACTION_STOP_HOLD)
        elif entry.get("busy_hold"):
            state, level = "Cleaning up after a hold", "busy"
        elif attention:
            state, detail, level = "Needs attention", attention, "warn"
            actions.append(ACTION_CLEAR_ATTENTION)
        elif not online:
            state = "Off" if entry.get("wakeable") else "Off, cannot be woken (no MAC address on record)"
            level = "off"
            if wake.get("state") == "held":
                state, level = f"Waking at {_clock_time(wake.get('at'))}", "busy"
                detail = "It disconnected a moment ago and may still be shutting down, so the wake is held back until then"
            elif wake.get("state") == "sent":
                state, level = "Waking", "busy"
                detail = f"Wake sent at {_clock_time(wake.get('at'))}"
            elif wake.get("state") == "failed":
                detail, level = f"Did not wake up after the wake sent at {_clock_time(wake.get('at'))}", "warn"
        elif not entry.get("capable"):
            state, level = "Client too old for holds", "warn"
        elif not entry.get("healthy"):
            state, level = "Display problem", "warn"
            detail = str(entry.get("display_problem") or "") or "Screen capture does not work on this PC"
        elif entry.get("afk_enabled"):
            state = "Busy with manual anti-AFK"
        elif not entry.get("holds_enabled"):
            state = "Online, holds switched off"
        else:
            state, level = "Ready", "ok"

        # A PC that cannot be woken, or cannot start by itself after a wake, still works
        # while it is on, so these are notes, not states.
        notes = []
        wake_problem = str(entry.get("wake_problem") or "")
        if wake_problem:
            notes.append(f"Wake-on-LAN problem: {wake_problem}")
        setup_problem = str(entry.get("setup_problem") or "")
        if setup_problem:
            notes.append(f"Not ready to run unattended: {setup_problem}")
        if notes and not detail and hold is None:
            detail = "; ".join(notes)
            if level in ("idle", "ok"):
                level = "warn"

        if hold is None and not entry.get("busy_hold"):
            if online:
                actions.append(ACTION_SHUTDOWN)
            else:
                if entry.get("wakeable") and not waking:
                    actions.append(ACTION_WAKE)
                actions.append(ACTION_FORGET)

        rows.append(
            HoldRow(
                key=key,
                name=str(entry.get("name") or entry.get("gamertag") or key),
                gamertag=str(entry.get("gamertag") or ""),
                online=online,
                holds_enabled=bool(entry.get("holds_enabled")),
                state=state,
                detail=detail,
                target=target,
                level=level,
                actions=tuple(actions),
                hold_id=hold_id,
            )
        )
    return rows


def held_client_names(snapshot: Any) -> set[str]:
    """Display names of connected clients that are busy with a hold (or cleaning up after one)."""
    if not isinstance(snapshot, dict):
        return set()
    return {str(entry.get("name")) for entry in snapshot.get("pool", []) if isinstance(entry, dict) and entry.get("online") and entry.get("busy_hold") and entry.get("name")}


def summary_line(snapshot: Any) -> str:
    if not isinstance(snapshot, dict):
        return "Waiting for the server…"
    rows = build_rows(snapshot)
    running = len(snapshot.get("holds", []))
    ready = sum(1 for row in rows if row.state == "Ready")
    wakeable = sum(1 for row in rows if row.state == "Off" and row.holds_enabled)
    api = "open" if snapshot.get("api_enabled") else "closed (no HOLD_API_KEYS on the server)"
    return f"Hold API {api}  ·  {running} running  ·  {ready} ready  ·  {wakeable} can be woken"


def log_lines(previous: Any, snapshot: Any) -> list[tuple[str, str]]:
    """(client name, text) for every hold that started, changed state or ended since ``previous``."""

    def index(data: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(data, dict):
            return {}
        return {str(hold.get("hold_id")): hold for hold in data.get("holds", []) if isinstance(hold, dict)}

    before, after = index(previous), index(snapshot)
    lines: list[tuple[str, str]] = []
    for hold_id, hold in after.items():
        old = before.get(hold_id)
        if old is None or old.get("state") != hold.get("state") or old.get("client_key") != hold.get("client_key"):
            name = str(hold.get("client_name") or hold.get("gamertag") or "?")
            state = STATE_LABELS.get(str(hold.get("state")), str(hold.get("state")))
            lines.append((name, f"[Hold] {hold.get('request_id')} for {format_target(hold)}: {state} - {hold.get('message') or ''}".rstrip(" -")))
    for hold_id, hold in before.items():
        if hold_id not in after:
            name = str(hold.get("client_name") or hold.get("gamertag") or "?")
            lines.append((name, f"[Hold] {hold.get('request_id')} for {format_target(hold)}: ended"))
    return lines
