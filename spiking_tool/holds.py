"""Hold request state machine for the spiking server.

Pure Python with no I/O: the server feeds events in (bot requests, client progress,
connects/disconnects, a clock tick) and drains ``HoldManager.outbox`` to perform the
resulting sends. Keeping it free of Socket.IO makes every path unit-testable.

A hold moves through ``booting`` -> ``ready_for_invite`` -> ``joining`` -> ``holding`` and
always ends in exactly one terminal state, ``done`` or ``failed``, with a reason.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

STATE_BOOTING = "booting"
STATE_READY = "ready_for_invite"
STATE_JOINING = "joining"
STATE_HOLDING = "holding"
STATE_DONE = "done"
STATE_FAILED = "failed"

ACTIVE_STATES = frozenset({STATE_BOOTING, STATE_READY, STATE_JOINING, STATE_HOLDING})
TERMINAL_STATES = frozenset({STATE_DONE, STATE_FAILED})

# Phases a client reports with ``hold_progress``.
PHASE_BOOTING = "booting"
PHASE_READY = "ready"
PHASE_JOINING = "joining"
PHASE_HOLDING = "holding"
PHASE_FAILED = "failed"
PHASE_RELEASED = "released"

REASON_NO_FREE_CLIENT = "no_free_client"
REASON_LIMIT_REACHED = "limit_reached"
REASON_INVALID_REQUEST = "invalid_request"
REASON_BOOT_FAILED = "boot_failed"
REASON_INVITE_TIMEOUT = "invite_timeout"
REASON_BEARD_ERROR = "beard_error"
REASON_JOIN_TIMEOUT = "join_timeout"
REASON_AFK_ERROR = "afk_error"
REASON_CLIENT_DISCONNECTED = "client_disconnected"
REASON_CANCELLED_BY_OPERATOR = "cancelled_by_operator"
REASON_RELEASED = "released"
REASON_RELEASED_BY_OPERATOR = "released_by_operator"

# Failure reasons a client may report once a gamertag has gone out.
_CLIENT_FAILURE_REASONS = frozenset({REASON_INVITE_TIMEOUT, REASON_BEARD_ERROR, REASON_JOIN_TIMEOUT, REASON_AFK_ERROR})
_DEFAULT_CLIENT_FAILURE = {
    STATE_READY: REASON_INVITE_TIMEOUT,
    STATE_JOINING: REASON_JOIN_TIMEOUT,
    STATE_HOLDING: REASON_AFK_ERROR,
}

MAX_REQUEST_ID_LENGTH = 100
MAX_LABEL_LENGTH = 200


def iso_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(timespec="seconds")


_GENERATION = re.compile(r"\bG(\d{1,2})\b", re.IGNORECASE)


def pc_generation(name: str) -> int:
    """The PC generation in a client name ("G6-SOT1" is 6, "G4-SOT2" is 4); 0 when the name has none."""
    match = _GENERATION.search(name or "")
    return int(match.group(1)) if match else 0


def client_key(gamertag: str) -> str:
    """Stable identity of a hold PC. Display names shift and sids change; the gamertag does not."""
    return gamertag.strip().lower()


def make_hold_id(owner: str, request_id: str) -> str:
    return f"{owner}:{request_id}"


@dataclass(frozen=True)
class HoldTimings:
    max_boot_attempts: int = 3
    wake_timeout: float = 240.0
    # A PC that just disconnected may still be shutting down, and would ignore a wake packet.
    # A wake waits until this long after the disconnect before it is sent.
    wake_grace: float = 60.0
    boot_timeout: float = 300.0
    pre_gamertag_deadline: float = 1200.0
    invite_window: float = 300.0
    join_timeout: float = 300.0
    reconnect_grace: float = 120.0
    cleanup_timeout: float = 300.0
    max_holds_per_owner: int = 2
    # Seconds a PC the server woke stays on after the bot released its hold, before it is
    # shut down; 0 leaves it running. A hold that ended any other way leaves the PC on.
    shutdown_after_hold: float = 600.0
    finished_retention: float = 3600.0


@dataclass
class PoolClient:
    """What the hold logic knows about one hold PC."""

    key: str
    gamertag: str
    name: str = ""
    online: bool = False
    capable: bool = False
    holds_enabled: bool = False
    healthy: bool = True
    afk_enabled: bool = False
    wakeable: bool = False
    # What the client says is wrong with its Wake-on-LAN setup ("" = fine, or not reported).
    wake_problem: str = ""
    # What else it says is missing for running unattended (automatic sign-in, virtual display).
    setup_problem: str = ""
    # Why the screen cannot be captured, while ``healthy`` is False.
    display_problem: str = ""
    needs_attention: str = ""
    busy_hold: Optional[str] = None
    cleanup_deadline: Optional[float] = None
    woken_by_server: bool = False
    # The bot released the hold this PC was woken for: shut it down once it has been idle long enough.
    shutdown_when_idle: bool = False
    idle_since: Optional[float] = None
    offline_since: Optional[float] = None
    # A wake that is held back until the PC has had time to finish shutting down.
    wake_at: Optional[float] = None
    # When the last wake packet went out, until the PC connects; and whether it took too long.
    wake_sent_at: Optional[float] = None
    wake_failed: bool = False

    @property
    def usable(self) -> bool:
        return self.holds_enabled and not self.needs_attention and self.busy_hold is None

    @property
    def free_online(self) -> bool:
        return self.usable and self.online and self.capable and self.healthy and not self.afk_enabled

    @property
    def free_wakeable(self) -> bool:
        return self.usable and not self.online and self.wakeable

    def wake_status(self) -> Optional[dict[str, str]]:
        """Where a wake of this PC stands, for the controller: held back, sent, or not answered."""
        if self.wake_at is not None:
            return {"state": "held", "at": iso_time(self.wake_at)}
        if self.wake_sent_at is not None:
            return {"state": "failed" if self.wake_failed else "sent", "at": iso_time(self.wake_sent_at)}
        return None

    def snapshot(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "gamertag": self.gamertag,
            "name": self.name,
            "online": self.online,
            "capable": self.capable,
            "holds_enabled": self.holds_enabled,
            "healthy": self.healthy,
            "afk_enabled": self.afk_enabled,
            "wakeable": self.wakeable,
            "wake_problem": self.wake_problem,
            "setup_problem": self.setup_problem,
            "display_problem": self.display_problem,
            "needs_attention": self.needs_attention,
            "busy_hold": self.busy_hold,
            "wake": self.wake_status(),
        }


@dataclass
class Hold:
    owner: str
    request_id: str
    target: dict[str, Any]
    created_at: float
    deadline_at: float
    state: str = STATE_BOOTING
    attempt: int = 1
    client_key: Optional[str] = None
    tried: set[str] = field(default_factory=set)
    waiting_wake: bool = False
    phase_deadline: Optional[float] = None
    disconnected_at: Optional[float] = None
    message: str = ""
    gamertag: str = ""
    reason: str = ""
    updated_at: float = 0.0
    holding_since: Optional[float] = None
    ended_at: Optional[float] = None

    @property
    def hold_id(self) -> str:
        return make_hold_id(self.owner, self.request_id)

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES


@dataclass(frozen=True)
class Effect:
    """One side effect for the server to perform.

    kind: ``bot`` (target=owner, data=hold_update payload), ``client`` (target=client key,
    event + data to emit), ``wake`` (target=client key), ``shutdown_pc`` (target=client key)
    or ``controller`` (state changed; push a fresh snapshot).
    """

    kind: str
    target: str = ""
    event: str = ""
    data: Optional[dict[str, Any]] = None


class HoldManager:
    def __init__(self, timings: HoldTimings | None = None) -> None:
        self.timings = timings or HoldTimings()
        self.holds: dict[str, Hold] = {}
        self.clients: dict[str, PoolClient] = {}
        self.outbox: list[Effect] = []

    # ------------------------------------------------------------------ helpers

    def drain(self) -> list[Effect]:
        effects, self.outbox = self.outbox, []
        return effects

    def _emit(self, kind: str, target: str = "", event: str = "", data: dict[str, Any] | None = None) -> None:
        self.outbox.append(Effect(kind, target, event, data))

    def _controller(self) -> None:
        if not self.outbox or self.outbox[-1].kind != "controller":
            self._emit("controller")

    @staticmethod
    def _slot(key: Optional[str]) -> str:
        """Opaque label for a client, so the bot never sees Max's client names."""
        if not key:
            return ""
        return "pc-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:6]

    def public_view(self, hold: Hold) -> dict[str, Any]:
        view: dict[str, Any] = {
            "request_id": hold.request_id,
            "state": hold.state,
            "attempt": hold.attempt,
            "message": hold.message,
            "at": iso_time(hold.updated_at or hold.created_at),
            "slot": self._slot(hold.client_key),
        }
        if hold.state == STATE_BOOTING:
            view["boot_deadline_at"] = iso_time(hold.deadline_at)
        if hold.state == STATE_READY and hold.phase_deadline is not None:
            view["invite_deadline_at"] = iso_time(hold.phase_deadline)
        if hold.gamertag and hold.state in (STATE_READY, STATE_JOINING, STATE_HOLDING):
            view["gamertag"] = hold.gamertag
        if hold.state in TERMINAL_STATES:
            view["reason"] = hold.reason
        return view

    def _bot_update(self, hold: Hold, now: float) -> None:
        hold.updated_at = now
        self._emit("bot", hold.owner, "hold_update", self.public_view(hold))
        self._controller()

    def hold_for_client(self, key: str) -> Optional[Hold]:
        for hold in self.holds.values():
            if hold.active and hold.client_key == key:
                return hold
        return None

    def active_holds(self) -> list[Hold]:
        return [hold for hold in self.holds.values() if hold.active]

    def snapshot(self) -> dict[str, Any]:
        """Everything the controller shows: open holds and the hold PC pool."""
        holds = []
        for hold in self.holds.values():
            if not hold.active:
                continue
            client = self.clients.get(hold.client_key or "")
            holds.append(
                {
                    "hold_id": hold.hold_id,
                    "request_id": hold.request_id,
                    "owner": hold.owner,
                    "for": hold.target,
                    "state": hold.state,
                    "attempt": hold.attempt,
                    "message": hold.message,
                    "client_key": hold.client_key,
                    "client_name": client.name if client else "",
                    "gamertag": client.gamertag if client else "",
                    "started_at": iso_time(hold.created_at),
                    "holding_since": iso_time(hold.holding_since) if hold.holding_since else None,
                }
            )
        pool = [client.snapshot() for client in sorted(self.clients.values(), key=lambda c: c.key)]
        return {"holds": holds, "pool": pool}

    # ------------------------------------------------------------- pool updates

    def register_known_client(
        self, gamertag: str, *, name: str = "", holds_enabled: bool = False, wakeable: bool = False, wake_problem: str = "", setup_problem: str = ""
    ) -> None:
        """Seed the pool from the registry so switched-off PCs can be woken."""
        key = client_key(gamertag)
        if not key:
            return
        client = self.clients.get(key)
        if client is None:
            client = self.clients[key] = PoolClient(key=key, gamertag=gamertag)
        client.name = name or client.name
        client.holds_enabled = holds_enabled
        client.wakeable = wakeable
        client.wake_problem = wake_problem
        client.setup_problem = setup_problem

    def client_online(
        self,
        gamertag: str,
        *,
        name: str,
        capable: bool,
        holds_enabled: bool,
        healthy: bool,
        afk_enabled: bool,
        wakeable: bool,
        now: float,
        hold_status: dict[str, Any] | None = None,
        wake_problem: str = "",
        setup_problem: str = "",
        display_problem: str = "",
    ) -> None:
        """A hold PC connected. ``hold_status`` is the hold it says it is running, if any."""
        key = client_key(gamertag)
        if not key:
            return
        client = self.clients.get(key)
        if client is None:
            client = self.clients[key] = PoolClient(key=key, gamertag=gamertag)
        client.gamertag = gamertag
        client.name = name
        client.online = True
        client.offline_since = None
        client.wake_at = None
        client.wake_sent_at = None
        client.wake_failed = False
        client.capable = capable
        client.holds_enabled = holds_enabled
        client.healthy = healthy
        client.afk_enabled = afk_enabled
        client.wakeable = wakeable
        client.wake_problem = wake_problem
        client.setup_problem = setup_problem
        client.display_problem = "" if healthy else display_problem
        if client.busy_hold is None:
            client.idle_since = now

        status = hold_status if isinstance(hold_status, dict) else {}
        reported_id = status.get("hold_id") or None
        hold = self.hold_for_client(key)

        if hold is not None and hold.waiting_wake:
            # The PC the server woke for this hold has arrived.
            hold.disconnected_at = None
            if reported_id:
                self._emit("client", key, "hold_end", {"hold_id": reported_id, "reason": "stale"})
            if client.capable and client.healthy and client.holds_enabled:
                self._start_on_client(hold, client, now)
            else:
                self._boot_failed(hold, "PC woke up but is not usable for holds", now)
        elif hold is not None and reported_id == hold.hold_id:
            hold.disconnected_at = None
        elif hold is not None:
            # The client program restarted and no longer has the hold the server gave it.
            if reported_id:
                self._emit("client", key, "hold_end", {"hold_id": reported_id, "reason": "stale"})
            if hold.state == STATE_BOOTING:
                self._boot_failed(hold, "client restarted while booting", now, from_client=True)
            else:
                self._finish(hold, STATE_FAILED, REASON_CLIENT_DISCONNECTED, "Client restarted and lost the hold", now, from_client=True)
            if client.busy_hold is not None and self.hold_for_client(key) is None:
                self._free_client(client, now)
        elif reported_id:
            if client.busy_hold is not None and client.busy_hold != reported_id:
                self._free_client(client, now)
            # If it reports the hold it is cleaning up, it stays reserved until it says "released".
            if reported_id in self.holds or status.get("phase") != PHASE_HOLDING:
                self._emit("client", key, "hold_end", {"hold_id": reported_id, "reason": "stale"})
            else:
                self._restore(key, status, now)
        elif client.busy_hold is not None:
            # Reconnected with nothing running: whatever it was cleaning up is gone.
            self._free_client(client, now)
        self._controller()

    def client_offline(self, key: str, now: float) -> None:
        client = self.clients.get(key)
        if client is None:
            return
        client.online = False
        client.offline_since = now
        client.afk_enabled = False
        hold = self.hold_for_client(key)
        if hold is not None and not hold.waiting_wake:
            hold.disconnected_at = now
        elif hold is None and client.busy_hold is not None:
            # It was only cleaning up after a finished hold; nothing left to wait for.
            client.busy_hold = None
            client.cleanup_deadline = None
        if hold is None:
            client.woken_by_server = False
            client.shutdown_when_idle = False
        self._controller()

    def update_client(
        self,
        key: str,
        *,
        holds_enabled: bool | None = None,
        healthy: bool | None = None,
        afk_enabled: bool | None = None,
        wakeable: bool | None = None,
        display_problem: str = "",
    ) -> None:
        client = self.clients.get(key)
        if client is None:
            return
        if holds_enabled is not None:
            client.holds_enabled = holds_enabled
        if healthy is not None:
            client.healthy = healthy
            client.display_problem = "" if healthy else display_problem
        if afk_enabled is not None:
            client.afk_enabled = afk_enabled
        if wakeable is not None:
            client.wakeable = wakeable
        self._controller()

    def clear_attention(self, key: str) -> None:
        client = self.clients.get(key)
        if client is not None and client.needs_attention:
            client.needs_attention = ""
            self._controller()

    def forget_client(self, key: str) -> bool:
        """Drop a switched-off PC from the pool (it returns if it ever connects again)."""
        client = self.clients.get(key)
        if client is None or client.online or client.busy_hold is not None:
            return False
        del self.clients[key]
        self._controller()
        return True

    def manual_wake(self, key: str, now: float) -> float:
        """
        Max asked for this PC to be woken. Returns how many seconds the wake is held back
        (0 = sent now). A PC woken this way is not shut down automatically later.
        """
        client = self.clients.get(key)
        if client is None:
            self._emit("wake", key)
            return 0.0
        client.woken_by_server = False
        client.shutdown_when_idle = False
        delay = self._wake(client, now) - now
        self._controller()
        return delay

    # ------------------------------------------------------------ bot requests

    def request(self, owner: str, request_id: Any, target: Any, now: float) -> dict[str, Any]:
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > MAX_REQUEST_ID_LENGTH:
            return {"accepted": False, "reason": REASON_INVALID_REQUEST, "message": "request_id must be a non-empty string"}
        cleaned_target = self._clean_target(target)
        if cleaned_target is None:
            return {"accepted": False, "reason": REASON_INVALID_REQUEST, "message": "'for' must be a string or an object of short strings"}

        hold_id = make_hold_id(owner, request_id)
        existing = self.holds.get(hold_id)
        if existing is not None:
            return {"accepted": True, "duplicate": True, **self.public_view(existing)}

        active_for_owner = sum(1 for hold in self.holds.values() if hold.active and hold.owner == owner)
        if active_for_owner >= self.timings.max_holds_per_owner:
            return {
                "accepted": False,
                "reason": REASON_LIMIT_REACHED,
                "message": f"this key already has {active_for_owner} active holds",
            }

        hold = Hold(
            owner=owner,
            request_id=request_id,
            target=cleaned_target,
            created_at=now,
            deadline_at=now + self.timings.pre_gamertag_deadline,
            updated_at=now,
        )
        if not self._assign(hold, now):
            return {"accepted": False, "reason": REASON_NO_FREE_CLIENT, "message": "no hold PC is free or can be woken"}
        self.holds[hold_id] = hold
        return {"accepted": True, **self.public_view(hold)}

    @staticmethod
    def _clean_target(target: Any) -> Optional[dict[str, Any]]:
        if isinstance(target, str):
            target = {"label": target}
        if not isinstance(target, dict) or not target:
            return None
        cleaned: dict[str, Any] = {}
        for field_name, value in target.items():
            if not isinstance(field_name, str) or len(field_name) > 40:
                return None
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                return None
            text = str(value)
            if len(text) > MAX_LABEL_LENGTH:
                return None
            cleaned[field_name] = text
        if len(cleaned) > 8:
            return None
        return cleaned

    def release(self, owner: str, request_id: Any, now: float) -> dict[str, Any]:
        hold = self.holds.get(make_hold_id(owner, request_id)) if isinstance(request_id, str) else None
        if hold is None:
            return {"ok": False, "reason": "unknown_request"}
        if hold.active:
            client = self.clients.get(hold.client_key or "")
            self._finish(hold, STATE_DONE, REASON_RELEASED, "Released by the bot", now)
            if client is not None and client.woken_by_server:
                # Only this way of ending a hold shuts the PC down again; after an error it
                # stays on, so what went wrong can be looked at.
                client.shutdown_when_idle = True
        return {"ok": True, **self.public_view(hold)}

    def sync(self, owner: str) -> list[dict[str, Any]]:
        return [self.public_view(hold) for hold in self.holds.values() if hold.owner == owner]

    def operator_stop(self, *, hold_id: str | None = None, key: str | None = None, now: float) -> bool:
        hold = self.holds.get(hold_id) if hold_id else None
        if hold is None and key:
            hold = self.hold_for_client(key)
        if hold is None or not hold.active:
            return False
        if hold.state == STATE_HOLDING:
            self._finish(hold, STATE_DONE, REASON_RELEASED_BY_OPERATOR, "Released from the controller", now)
        else:
            self._finish(hold, STATE_FAILED, REASON_CANCELLED_BY_OPERATOR, "Stopped from the controller", now)
        return True

    # --------------------------------------------------------- client reports

    def client_progress(self, key: str, hold_id: str, phase: str, data: dict[str, Any] | None, now: float) -> None:
        data = data or {}
        client = self.clients.get(key)
        if phase == PHASE_RELEASED:
            if client is not None and client.busy_hold == hold_id:
                self._free_client(client, now)
                self._controller()
            return

        hold = self.holds.get(hold_id)
        if hold is None or not hold.active or hold.client_key != key:
            # The client is working on something the server no longer wants.
            self._emit("client", key, "hold_end", {"hold_id": hold_id, "reason": "stale"})
            return

        message = str(data.get("message") or "")[:MAX_LABEL_LENGTH]
        if phase == PHASE_BOOTING:
            if hold.state == STATE_BOOTING and message and message != hold.message:
                hold.message = message
                self._bot_update(hold, now)
        elif phase == PHASE_READY:
            if hold.state != STATE_BOOTING:
                return
            hold.state = STATE_READY
            hold.gamertag = str(data.get("gamertag") or (client.gamertag if client else ""))
            hold.phase_deadline = now + self.timings.invite_window
            hold.message = message or "Waiting for the invite"
            self._bot_update(hold, now)
        elif phase == PHASE_JOINING:
            if hold.state != STATE_READY:
                return
            hold.state = STATE_JOINING
            hold.phase_deadline = now + self.timings.join_timeout
            hold.message = message or "Invite accepted, loading onto the ship"
            self._bot_update(hold, now)
        elif phase == PHASE_HOLDING:
            if hold.state not in (STATE_READY, STATE_JOINING):
                return
            hold.state = STATE_HOLDING
            hold.phase_deadline = None
            hold.holding_since = now
            hold.message = message or "On the ship with anti-AFK active"
            self._bot_update(hold, now)
        elif phase == PHASE_FAILED:
            if hold.state == STATE_BOOTING:
                self._boot_failed(hold, message or "boot failed", now, from_client=True)
                return
            reason = str(data.get("reason") or "")
            if reason not in _CLIENT_FAILURE_REASONS:
                reason = _DEFAULT_CLIENT_FAILURE[hold.state]
            self._finish(hold, STATE_FAILED, reason, message or reason, now, from_client=True)
        else:
            logger.warning("Ignoring unknown hold phase %r from %s", phase, key)

    def _restore(self, key: str, status: dict[str, Any], now: float) -> None:
        """Rebuild a running hold after a server restart from what the client reports."""
        owner = status.get("owner")
        request_id = status.get("request_id")
        client = self.clients.get(key)
        target = self._clean_target(status.get("for"))
        if not isinstance(owner, str) or not isinstance(request_id, str) or client is None or target is None:
            self._emit("client", key, "hold_end", {"hold_id": status.get("hold_id"), "reason": "stale"})
            return
        if make_hold_id(owner, request_id) != status.get("hold_id"):
            self._emit("client", key, "hold_end", {"hold_id": status.get("hold_id"), "reason": "stale"})
            return
        hold = Hold(
            owner=owner,
            request_id=request_id,
            target=target,
            created_at=now,
            deadline_at=now,
            state=STATE_HOLDING,
            client_key=key,
            gamertag=client.gamertag,
            message="Hold restored after a server restart",
            holding_since=now,
        )
        self.holds[hold.hold_id] = hold
        client.busy_hold = hold.hold_id
        client.idle_since = None
        logger.info("Restored hold %s on %s after restart", hold.hold_id, key)
        self._bot_update(hold, now)

    # ---------------------------------------------------------------- the clock

    def tick(self, now: float) -> None:
        timings = self.timings
        for hold in list(self.holds.values()):
            if not hold.active:
                continue
            if hold.disconnected_at is not None and now - hold.disconnected_at >= timings.reconnect_grace:
                if hold.state == STATE_BOOTING:
                    self._boot_failed(hold, "client disconnected while booting", now)
                else:
                    self._finish(hold, STATE_FAILED, REASON_CLIENT_DISCONNECTED, "Client disconnected and did not come back", now)
            elif hold.state == STATE_BOOTING and now >= hold.deadline_at:
                self._finish(hold, STATE_FAILED, REASON_BOOT_FAILED, "No client reached the main menu before the deadline", now)
            elif hold.phase_deadline is not None and now >= hold.phase_deadline:
                if hold.state == STATE_BOOTING:
                    self._boot_failed(hold, "PC did not wake up in time" if hold.waiting_wake else "game did not reach the main menu in time", now)
                elif hold.state == STATE_READY:
                    self._finish(hold, STATE_FAILED, REASON_INVITE_TIMEOUT, "No invite arrived in time", now)
                elif hold.state == STATE_JOINING:
                    self._finish(hold, STATE_FAILED, REASON_JOIN_TIMEOUT, "Client did not finish loading onto the ship", now)

        for client in self.clients.values():
            if client.busy_hold is not None and client.cleanup_deadline is not None and now >= client.cleanup_deadline:
                self._free_client(client, now)
                self._controller()
            if client.wake_at is not None and now >= client.wake_at:
                client.wake_at = None
                if not client.online:
                    client.wake_sent_at = now
                    self._emit("wake", client.key)
                    hold = self.hold_for_client(client.key)
                    if hold is not None and hold.waiting_wake:
                        hold.message = "Waking the PC"
                        self._bot_update(hold, now)
                    self._controller()
            if client.wake_sent_at is not None and not client.wake_failed and now - client.wake_sent_at >= timings.wake_timeout:
                client.wake_failed = True  # shown in the controller until it connects or is woken again
                self._controller()
            if (
                timings.shutdown_after_hold > 0
                and client.shutdown_when_idle
                and client.online
                and client.busy_hold is None
                and client.idle_since is not None
                and now - client.idle_since >= timings.shutdown_after_hold
            ):
                # ``woken_by_server`` stays until the PC is off: if another hold lands on it
                # first, that hold's release shuts it down again.
                client.shutdown_when_idle = False
                self._emit("shutdown_pc", client.key)

        for hold_id, hold in list(self.holds.items()):
            if not hold.active and hold.ended_at is not None and now - hold.ended_at >= timings.finished_retention:
                del self.holds[hold_id]

    # ----------------------------------------------------------- transitions

    def _assign(self, hold: Hold, now: float) -> bool:
        # The newest PC generation first, read from the client name (G6-SOT1 before G4-SOT1),
        # also when that PC has to be woken while an older one is already on (Max's choice:
        # the G6s are more powerful). Within a generation: one that is on before one that is
        # off, then by gamertag.
        candidates = sorted(
            (client for client in self.clients.values() if client.key not in hold.tried and (client.free_online or client.free_wakeable)),
            key=lambda c: (-pc_generation(c.name), not c.online, c.key),
        )
        if candidates:
            client = candidates[0]
            self._reserve(hold, client)
            if client.online:
                self._start_on_client(hold, client, now)
                return True
            client.woken_by_server = True
            hold.waiting_wake = True
            wake_at = self._wake(client, now)
            hold.phase_deadline = wake_at + self.timings.wake_timeout
            hold.message = "Waking the PC" if wake_at <= now else "Waiting for the PC to finish shutting down before waking it"
            self._bot_update(hold, now)
            return True
        return False

    def _wake(self, client: PoolClient, now: float) -> float:
        """Send the wake, or hold it back until the PC has had time to shut down. Returns when it goes out."""
        wake_at = now
        if client.offline_since is not None:
            wake_at = max(now, client.offline_since + self.timings.wake_grace)
        client.wake_failed = False
        if wake_at <= now:
            client.wake_at = None
            client.wake_sent_at = now
            self._emit("wake", client.key)
        else:
            client.wake_at = wake_at
            client.wake_sent_at = None
        return wake_at

    @staticmethod
    def _reserve(hold: Hold, client: PoolClient) -> None:
        hold.client_key = client.key
        hold.disconnected_at = None
        client.busy_hold = hold.hold_id
        client.cleanup_deadline = None
        client.idle_since = None
        client.shutdown_when_idle = False

    def _start_on_client(self, hold: Hold, client: PoolClient, now: float) -> None:
        hold.waiting_wake = False
        hold.phase_deadline = now + self.timings.boot_timeout
        hold.message = "Launching the game"
        self._emit(
            "client",
            client.key,
            "hold_start",
            {
                "hold_id": hold.hold_id,
                "owner": hold.owner,
                "request_id": hold.request_id,
                "for": hold.target,
                "boot_timeout": self.timings.boot_timeout,
                "invite_window": self.timings.invite_window,
                "join_timeout": self.timings.join_timeout,
            },
        )
        self._bot_update(hold, now)

    def _free_client(self, client: PoolClient, now: float) -> None:
        client.busy_hold = None
        client.cleanup_deadline = None
        client.idle_since = now

    def _detach_client(self, hold: Hold, reason: str, now: float, *, tell_client: bool) -> None:
        client = self.clients.get(hold.client_key or "")
        if client is None or client.busy_hold != hold.hold_id:
            return
        if client.online:
            if tell_client:
                self._emit("client", client.key, "hold_end", {"hold_id": hold.hold_id, "reason": reason})
            # Stays reserved until it reports ``released`` (or the cleanup timeout passes).
            client.cleanup_deadline = now + self.timings.cleanup_timeout
        else:
            if client.wake_at is not None:
                # The wake held back for this hold never went out: it is no longer wanted,
                # and the server did not wake this PC after all.
                client.wake_at = None
                client.woken_by_server = False
            self._free_client(client, now)

    def _boot_failed(self, hold: Hold, why: str, now: float, *, from_client: bool = False) -> None:
        failed_key = hold.client_key
        client = self.clients.get(failed_key or "")
        if client is not None:
            client.needs_attention = why
        logger.warning("Hold %s: boot attempt %s failed on %s: %s", hold.hold_id, hold.attempt, failed_key, why)
        self._detach_client(hold, REASON_BOOT_FAILED, now, tell_client=not from_client)
        if failed_key:
            hold.tried.add(failed_key)
        hold.client_key = None
        hold.waiting_wake = False
        hold.phase_deadline = None
        hold.disconnected_at = None

        if hold.attempt >= self.timings.max_boot_attempts:
            self._finish(hold, STATE_FAILED, REASON_BOOT_FAILED, f"All {hold.attempt} boot attempts failed (last: {why})", now)
            return
        hold.attempt += 1
        if not self._assign(hold, now):
            self._finish(hold, STATE_FAILED, REASON_BOOT_FAILED, f"No other hold PC available (last: {why})", now)

    def _finish(self, hold: Hold, state: str, reason: str, message: str, now: float, *, from_client: bool = False) -> None:
        self._detach_client(hold, reason, now, tell_client=not from_client)
        hold.state = state
        hold.reason = reason
        hold.message = message
        hold.phase_deadline = None
        hold.waiting_wake = False
        hold.disconnected_at = None
        hold.ended_at = now
        logger.info("Hold %s ended: %s (%s) %s", hold.hold_id, state, reason, message)
        self._bot_update(hold, now)
