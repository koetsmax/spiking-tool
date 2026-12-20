"""Fleet automation: the spiking logic that used to live in the controller window.

The server owns the fleet settings (region, port spiking, auto spike, desired port, sail
stagger) and decides when clients are reset and when they sail. A controller is a remote:
it changes settings and presses buttons, but the fleet carries on without one.

Pure Python like ``holds.py``: reports and commands go in, ``Command`` objects come out
of ``drain()`` for the server to send. No sockets, no files, and the clock is passed in.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from spiking_tool.client_status import PENDING_STATUS, StatusTrack, apply_status, clear_match, is_ready
from spiking_tool.ship_sail_delay import DEFAULT_SHIP_SAIL_COOLDOWNS, compute_sail_delay

logger = logging.getLogger(__name__)

DEFAULT_REGION = "US East - Washington DC (NY)"
DEFAULT_SHIP_TYPE = "Brigantine"
SHIP_TYPES = ("Sloop", "Brigantine", "Galleon", "Captaincy")
HELD_STATUS = "Hold"
MAX_SAIL_COOLDOWN_SECONDS = 120.0
MAX_TEXT_LENGTH = 120
# A client that still says "Ready" this long after it was told to sail is told again.
SAIL_RESEND_SECONDS = 30.0

MODE_OFF = "off"
MODE_AUTO_SPIKE = "auto_spike"
MODE_DESIRED_PORT = "desired_port"

SETTING_NAMES = ("region", "portspike", "auto_spike", "number_of_ships", "desired_port_mode", "desired_port", "sail_cooldowns")


@dataclass(frozen=True)
class Command:
    """Send ``event`` with ``data`` to the client called ``client``."""

    client: str
    event: str
    data: Any = None


@dataclass
class FleetSettings:
    region: str = DEFAULT_REGION
    portspike: bool = False
    auto_spike: bool = False
    number_of_ships: Optional[int] = None
    desired_port_mode: bool = False
    desired_port: Optional[str] = None
    sail_cooldowns: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_SHIP_SAIL_COOLDOWNS))


@dataclass
class FleetClient(StatusTrack):
    name: str = ""
    # Ticked in the controller's "Active" column: part of fleet actions and of the automation.
    active: bool = True
    # Busy with a hold: not part of the fleet until the hold is over.
    held: bool = False
    ship_type: str = DEFAULT_SHIP_TYPE
    sail_sent_at: Optional[float] = None


class SettingError(ValueError):
    """A setting change was refused; the message says why."""


def _port_digits(value: Any) -> str:
    text = str(value).strip()
    if isinstance(value, bool) or not text.isdigit() or len(text) > 3:
        raise SettingError("the port is the last three digits of the server port, for example 042")
    return text.zfill(3)


class FleetManager:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.settings = FleetSettings()
        self.clients: dict[str, FleetClient] = {}
        # Names unticked in the "Active" column, remembered while the client is away.
        self._inactive: set[str] = set()
        self.last_result = ""
        self._clock = clock
        self._commands: list[Command] = []

    # ------------------------------------------------------------- plumbing

    def drain(self) -> list[Command]:
        commands, self._commands = self._commands, []
        return commands

    def _send(self, client: str, event: str, data: Any = None) -> None:
        self._commands.append(Command(client, event, data))

    def fleet(self) -> list[FleetClient]:
        """The clients fleet actions and the automation apply to."""
        return [client for client in self.clients.values() if client.active and not client.held]

    # --------------------------------------------------------------- roster

    def add_client(self, name: str, *, held: bool = False) -> None:
        self.clients[name] = FleetClient(name=name, active=name not in self._inactive, held=held)
        if not held:
            self._push_settings_to(name)

    def remove_client(self, name: str) -> None:
        self.clients.pop(name, None)

    def _push_settings_to(self, name: str) -> None:
        self._send(name, "region", self.settings.region)
        self._send(name, "portspiking", self.settings.portspike)

    def set_active(self, name: str, active: bool) -> None:
        if active:
            self._inactive.discard(name)
        else:
            self._inactive.add(name)
        client = self.clients.get(name)
        if client is not None and client.active != active:
            client.active = active
            self.evaluate()

    def set_held(self, names: Iterable[str]) -> None:
        """Tell the fleet which clients are busy with a hold right now."""
        held = set(names)
        for client in self.clients.values():
            if client.held == (client.name in held):
                continue
            client.held = client.name in held
            clear_match(client)
            client.sail_sent_at = None
            if client.held:
                client.status = HELD_STATUS
            else:
                # Back in the fleet: it missed any setting changes made during the hold.
                client.status = PENDING_STATUS
                self._push_settings_to(client.name)

    def set_ship(self, name: str, ship_type: Any) -> None:
        client = self.clients.get(name)
        if client is not None and ship_type in SHIP_TYPES:
            client.ship_type = ship_type

    # ------------------------------------------------------------- settings

    def set_setting(self, name: str, value: Any) -> None:
        """Change one setting. Raises ``SettingError`` with a readable reason when refused."""
        settings = self.settings
        if name == "region":
            if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT_LENGTH:
                raise SettingError("the region must be a region name")
            settings.region = value
            for client in self.clients.values():
                if not client.held:
                    self._send(client.name, "region", value)
        elif name == "portspike":
            settings.portspike = self._flag(value)
            for client in self.clients.values():
                if not client.held:
                    self._send(client.name, "portspiking", settings.portspike)
        elif name == "auto_spike":
            settings.auto_spike = self._flag(value)
            if settings.auto_spike:
                settings.desired_port_mode = False
                self.last_result = ""
        elif name == "number_of_ships":
            settings.number_of_ships = self._ship_count(value)
        elif name == "desired_port_mode":
            settings.desired_port_mode = self._flag(value)
            if settings.desired_port_mode:
                settings.auto_spike = False
                self.last_result = ""
        elif name == "desired_port":
            settings.desired_port = None if value is None or str(value).strip() == "" else _port_digits(value)
        elif name == "sail_cooldowns":
            settings.sail_cooldowns = self._cooldowns(value)
        else:
            raise SettingError(f"unknown setting {name!r}")
        self.evaluate()

    @staticmethod
    def _flag(value: Any) -> bool:
        if not isinstance(value, bool):
            raise SettingError("expected true or false")
        return value

    @staticmethod
    def _ship_count(value: Any) -> Optional[int]:
        if value is None or str(value).strip() == "":
            return None
        text = str(value).strip()
        if isinstance(value, bool) or not text.isdigit() or not 1 <= int(text) <= 99:
            raise SettingError("the number of ships must be a whole number of 1 or more")
        return int(text)

    def _cooldowns(self, value: Any) -> dict[str, float]:
        if not isinstance(value, dict):
            raise SettingError("the sail stagger must give seconds per ship type")
        cooldowns = dict(self.settings.sail_cooldowns)
        for ship_type, seconds in value.items():
            if ship_type not in DEFAULT_SHIP_SAIL_COOLDOWNS:
                raise SettingError(f"unknown ship type {ship_type!r}")
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 <= seconds <= MAX_SAIL_COOLDOWN_SECONDS:
                raise SettingError(f"the sail stagger is between 0 and {MAX_SAIL_COOLDOWN_SECONDS:g} seconds")
            cooldowns[ship_type] = float(seconds)
        return cooldowns

    # -------------------------------------------------------------- reports

    def report_status(self, name: str, status: Any, match: Any = None) -> None:
        """A client reported a status, or joined a server (``status`` is then the management port)."""
        client = self.clients.get(name)
        if client is None or client.held:
            return
        try:
            apply_status(client, status, match)
        except (KeyError, TypeError, ValueError):
            # Server details that cannot be read still leave the port, which is what the automation needs.
            logger.warning("Match details from %s could not be read: %r", name, match)
            try:
                apply_status(client, status, None)
            except (KeyError, TypeError, ValueError):
                logger.warning("Ignoring a status report from %s that could not be read: %r", name, status)
                return
        if not is_ready(client.status):
            client.sail_sent_at = None
        self.evaluate(reporting=client)

    # ------------------------------------------------------- manual actions

    def manual_event(self, event: str, targets: Optional[Iterable[str]] = None, *, sail_delay: Optional[float] = None) -> list[str]:
        """A controller button: send ``event`` to ``targets`` (default: the whole fleet). Returns who got it."""
        if targets is None:
            clients = self.fleet()
        else:
            wanted = set(targets)
            clients = [client for client in self.clients.values() if client.name in wanted and not client.held]
        if event == "sail":
            self._sail(clients, fixed_delay=sail_delay, force=True)
        elif event == "reset":
            for client in clients:
                self._reset(client)
        else:
            for client in clients:
                if event == "forget_match":
                    clear_match(client)
                    client.status = PENDING_STATUS
                self._send(client.name, event, [client.name])
        return [client.name for client in clients]

    def _reset(self, client: FleetClient) -> None:
        clear_match(client)
        client.sail_sent_at = None
        self._send(client.name, "reset", [client.name])

    def _sail(self, clients: list[FleetClient], *, fixed_delay: Optional[float] = None, force: bool = False) -> None:
        """Tell clients to sail, bigger ships first so every crew ends up on the same server."""
        now = self._clock()
        fleet_ship_types = [client.ship_type for client in clients]
        for client in clients:
            if not force and client.sail_sent_at is not None and now - client.sail_sent_at < SAIL_RESEND_SECONDS:
                continue
            delay = fixed_delay if fixed_delay is not None else compute_sail_delay(client.ship_type, fleet_ship_types, self.settings.sail_cooldowns)
            client.sail_sent_at = now
            self._send(client.name, "sail", {"clients": [client.name], "sail_delay_seconds": delay})

    # ----------------------------------------------------------- automation

    @property
    def mode(self) -> str:
        if self.settings.desired_port_mode:
            return MODE_DESIRED_PORT
        if self.settings.auto_spike:
            return MODE_AUTO_SPIKE
        return MODE_OFF

    def biggest_match(self, clients: Optional[list[FleetClient]] = None) -> Optional[dict[str, Any]]:
        """The server most clients are on: ``{"size", "port", "clients"}``, or None when nobody is matched."""
        groups: dict[str, list[str]] = {}
        for client in self.fleet() if clients is None else clients:
            port = client.match.management_port_digits if client.match is not None else client.port
            if port is not None:
                groups.setdefault(port, []).append(client.name)
        if not groups:
            return None
        port = max(groups, key=lambda key: len(groups[key]))
        return {"size": len(groups[port]), "port": port, "clients": list(groups[port])}

    def evaluate(self, reporting: Optional[FleetClient] = None) -> None:
        """Let the automation act on the current state. ``reporting`` is the client whose report came in."""
        settings = self.settings
        if settings.desired_port_mode:
            if settings.desired_port is None:
                return
            # A report only concerns its own client; a setting change looks at the whole fleet.
            for client in self.fleet() if reporting is None else [reporting]:
                if not settings.desired_port_mode:
                    break
                if client.active and not client.held:
                    self._desired_port_step(client)
        elif settings.auto_spike:
            self._auto_spike_step()

    def _desired_port_step(self, client: FleetClient) -> None:
        settings = self.settings
        if client.port is not None:
            if int(client.port) == int(settings.desired_port or -1):
                self.last_result = f"Port {client.port} found on {client.name}"
                logger.info("Desired port mode: %s; switching the mode off", self.last_result)
                settings.desired_port_mode = False
                settings.desired_port = None
            else:
                logger.info("Desired port mode: %s is on port %s, not %s; resetting it", client.name, client.port, settings.desired_port)
                self._reset(client)
        elif is_ready(client.status):
            self._sail([client])

    def _auto_spike_step(self) -> None:
        settings = self.settings
        fleet = self.fleet()
        wanted = settings.number_of_ships
        if not fleet or wanted is None:
            return
        if all(client.port is not None for client in fleet):
            biggest = self.biggest_match(fleet)
            size = biggest["size"] if biggest else 0
            if biggest is not None and size >= wanted:
                self.last_result = f"Match of {size} found on port {biggest['port']} ({', '.join(biggest['clients'])})"
                # Stop here, so nothing the fleet reports later can undo a match that was found.
                logger.info("Auto spike: %s; switching auto spike off", self.last_result)
                settings.auto_spike = False
            else:
                logger.info("Auto spike: biggest match is %s of the %s wanted; resetting %s clients", size, wanted, len(fleet))
                for client in fleet:
                    self._reset(client)
        elif all(is_ready(client.status) for client in fleet):
            self._sail(fleet)

    def status_line(self) -> str:
        """One line for the controller about what the automation is doing."""
        settings = self.settings
        fleet = self.fleet()
        if settings.desired_port_mode:
            if settings.desired_port is None:
                return "Desired port mode: enter a port to start"
            return f"Desired port mode: resetting until a client lands on port {settings.desired_port}"
        if settings.auto_spike:
            if settings.number_of_ships is None:
                return "Auto spike: enter the number of ships to start"
            if not fleet:
                return "Auto spike: no active clients"
            if settings.number_of_ships > len(fleet):
                return f"Auto spike: {settings.number_of_ships} ships wanted but only {len(fleet)} active clients"
            matched = sum(1 for client in fleet if client.port is not None)
            biggest = self.biggest_match(fleet)
            return f"Auto spike: {matched} of {len(fleet)} clients matched, biggest match {biggest['size'] if biggest else 0} of the {settings.number_of_ships} wanted"
        return self.last_result

    # ------------------------------------------------------ views and saving

    def snapshot(self) -> dict[str, Any]:
        """What a controller needs to show the fleet's settings and what the automation is doing."""
        settings = self.settings
        return {
            "settings": {
                "region": settings.region,
                "portspike": settings.portspike,
                "auto_spike": settings.auto_spike,
                "number_of_ships": settings.number_of_ships,
                "desired_port_mode": settings.desired_port_mode,
                "desired_port": settings.desired_port,
                "sail_cooldowns": dict(settings.sail_cooldowns),
            },
            "clients": [{"name": client.name, "active": client.active, "held": client.held} for client in self.clients.values()],
            "automation": {"mode": self.mode, "message": self.status_line()},
            "biggest_match": self.biggest_match(),
        }

    def saved(self) -> dict[str, Any]:
        """Settings worth keeping over a server restart.

        The two automation modes are left out on purpose: a server that comes back up starts
        with them off instead of resetting ships before every client has reconnected.
        """
        settings = self.settings
        return {
            "region": settings.region,
            "portspike": settings.portspike,
            "number_of_ships": settings.number_of_ships,
            "sail_cooldowns": dict(settings.sail_cooldowns),
            "inactive_clients": sorted(self._inactive),
        }

    def restore(self, data: Any) -> None:
        """Load what ``saved()`` produced; anything unreadable keeps its default."""
        if not isinstance(data, dict):
            return
        for name in ("region", "portspike", "number_of_ships", "sail_cooldowns"):
            if name not in data:
                continue
            try:
                self.set_setting(name, data[name])
            except SettingError as error:
                logger.warning("Ignoring saved fleet setting %s=%r: %s", name, data[name], error)
        inactive = data.get("inactive_clients")
        if isinstance(inactive, list):
            self._inactive = {name for name in inactive if isinstance(name, str)}
        self.drain()
