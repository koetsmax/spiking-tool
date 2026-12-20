"""Server settings, read from the process environment (Portainer in production)."""

from __future__ import annotations

import hmac
import json
import logging
import os
from dataclasses import dataclass, field, replace
from typing import Mapping, Optional

from spiking_tool.holds import HoldTimings
from spiking_tool.wol import interface_exists

logger = logging.getLogger(__name__)

_TRUE = {"1", "true", "yes", "on"}

# Where the saved state goes when REGISTRY_PATH is not set: a "data" folder beside server.py,
# which works for a run straight from the repo. The Docker image sets
# REGISTRY_PATH=/data/clients.json itself, where /data is a volume.
DEFAULT_STATE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _TRUE


def _names(env: Mapping[str, str], name: str) -> tuple[str, ...]:
    """A comma-separated setting as a tuple, without empty entries."""
    return tuple(part.strip() for part in (env.get(name) or "").split(",") if part.strip())


def _number(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("Ignoring %s=%r (not a number); using %s", name, raw, default)
        return default


def parse_hold_api_keys(raw: str | None) -> dict[str, str]:
    """``owner:key,owner2:key2`` or a JSON object of owner -> key."""
    if not raw or not raw.strip():
        return {}
    text = raw.strip()
    keys: dict[str, str] = {}
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise ValueError("HOLD_API_KEYS is not valid JSON") from exc
        if not isinstance(parsed, dict):
            raise ValueError("HOLD_API_KEYS JSON must be an object of owner -> key")
        keys = {str(owner).strip(): str(key).strip() for owner, key in parsed.items()}
    else:
        for part in text.split(","):
            if not part.strip():
                continue
            owner, separator, key = part.partition(":")
            if not separator:
                raise ValueError("HOLD_API_KEYS entries must look like owner:key")
            keys[owner.strip()] = key.strip()
    for owner, key in keys.items():
        if not owner or ":" in owner:
            raise ValueError("HOLD_API_KEYS owner names must be non-empty and contain no ':'")
        if len(key) < 16:
            raise ValueError(f"HOLD_API_KEYS key for {owner!r} is too short (use at least 16 characters)")
    return keys


def _registry_path(env: Mapping[str, str]) -> str:
    return env.get("REGISTRY_PATH", "").strip() or os.path.join(DEFAULT_STATE_DIR, "clients.json")


def _fleet_state_path(env: Mapping[str, str]) -> str:
    """FLEET_STATE_PATH, or fleet.json beside the hold PC list."""
    explicit = env.get("FLEET_STATE_PATH", "").strip()
    if explicit:
        return explicit
    return os.path.join(os.path.dirname(_registry_path(env)), "fleet.json")


def _folder_problem(path: str) -> str:
    """Why nothing can be saved at ``path`` ("" when it can): its folder is created if needed."""
    directory = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as error:
        return error.strerror or str(error)
    return "" if os.access(directory, os.W_OK) else "Permission denied"


def keys_match(provided: object, expected: str) -> bool:
    """Constant-time comparison that tolerates missing or non-string input."""
    if not isinstance(provided, str) or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


@dataclass(frozen=True)
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 5000
    controller_key: str = ""
    client_key: str = ""
    require_client_key: bool = False
    hold_api_keys: dict[str, str] = field(default_factory=dict)
    registry_path: str = ""
    # Where the fleet settings (region, port spiking, sail stagger) are kept over restarts.
    fleet_state_path: str = ""
    wol_port: int = 9
    wol_repeats: int = 3
    # Network interfaces the wake packet is also sent out of (WOL_INTERFACE): needed when the
    # hold PCs are in another VLAN than the server's main connection.
    wol_interfaces: tuple[str, ...] = ()
    # Extra broadcast addresses to send the wake packet to (WOL_BROADCAST).
    wol_broadcasts: tuple[str, ...] = ()
    timings: HoldTimings = field(default_factory=HoldTimings)

    def owner_for_api_key(self, provided: object) -> Optional[str]:
        """Check every key so the time taken does not depend on which one matched."""
        match: Optional[str] = None
        for owner, key in self.hold_api_keys.items():
            if keys_match(provided, key):
                match = owner
        return match

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ServerConfig":
        env = os.environ if env is None else env
        defaults = HoldTimings()
        timings = HoldTimings(
            max_boot_attempts=int(_number(env, "HOLD_MAX_BOOT_ATTEMPTS", defaults.max_boot_attempts)),
            wake_timeout=_number(env, "HOLD_WAKE_TIMEOUT_SECONDS", defaults.wake_timeout),
            wake_grace=_number(env, "HOLD_WAKE_GRACE_SECONDS", defaults.wake_grace),
            boot_timeout=_number(env, "HOLD_BOOT_TIMEOUT_SECONDS", defaults.boot_timeout),
            pre_gamertag_deadline=_number(env, "HOLD_PRE_GAMERTAG_DEADLINE_SECONDS", defaults.pre_gamertag_deadline),
            invite_window=_number(env, "HOLD_INVITE_WINDOW_SECONDS", defaults.invite_window),
            join_timeout=_number(env, "HOLD_JOIN_TIMEOUT_SECONDS", defaults.join_timeout),
            reconnect_grace=_number(env, "HOLD_RECONNECT_GRACE_SECONDS", defaults.reconnect_grace),
            max_holds_per_owner=int(_number(env, "HOLD_MAX_PER_KEY", defaults.max_holds_per_owner)),
            shutdown_after_hold=_number(env, "HOLD_SHUTDOWN_AFTER_SECONDS", defaults.shutdown_after_hold),
        )
        return cls(
            host=env.get("HOST", "").strip() or "0.0.0.0",
            port=int(_number(env, "PORT", 5000)),
            controller_key=env.get("CONTROLLER_KEY", "").strip(),
            client_key=env.get("CLIENT_KEY", "").strip(),
            require_client_key=_flag(env, "REQUIRE_CLIENT_KEY", False),
            hold_api_keys=parse_hold_api_keys(env.get("HOLD_API_KEYS")),
            registry_path=_registry_path(env),
            fleet_state_path=_fleet_state_path(env),
            wol_port=int(_number(env, "WOL_PORT", 9)),
            wol_repeats=int(_number(env, "WOL_REPEATS", 3)),
            wol_interfaces=_names(env, "WOL_INTERFACE"),
            wol_broadcasts=_names(env, "WOL_BROADCAST"),
            timings=timings,
        )

    def with_writable_paths(self) -> "ServerConfig":
        """
        Check that the saved state can be written, once, at startup.

        A path that cannot be used (typically the Docker path /data/... in a .env that is
        used for a run outside Docker) is replaced by the default folder beside server.py,
        with a warning, instead of failing on every save later.
        """
        changes: dict[str, str] = {}
        for name, filename in (("registry_path", "clients.json"), ("fleet_state_path", "fleet.json")):
            path = getattr(self, name)
            problem = _folder_problem(path) if path else ""
            if not problem:
                continue
            fallback = os.path.join(DEFAULT_STATE_DIR, filename)
            if os.path.abspath(path) == os.path.abspath(fallback) or _folder_problem(fallback):
                logger.error("%s cannot be written (%s): what it holds is lost on restart", path, problem)
                continue
            logger.warning(
                "%s cannot be written here (%s); using %s instead. /data only exists in the Docker image: "
                "remove REGISTRY_PATH from .env for a run outside Docker",
                path,
                problem,
                fallback,
            )
            changes[name] = fallback
        return replace(self, **changes) if changes else self

    def log_summary(self) -> None:
        # Key lengths help spot a key that was changed on the way in: a shell that loads .env
        # expands "$" and strips quotes, while Docker's --env-file keeps quotes as part of the value.
        keys = {"CONTROLLER_KEY": self.controller_key, "CLIENT_KEY": self.client_key}
        keys.update({f"HOLD_API_KEYS[{owner}]": key for owner, key in self.hold_api_keys.items()})
        for name, key in keys.items():
            if not key:
                continue
            logger.info("%s is set (%d characters)", name, len(key))
            if key[0] in "'\"" or key[-1] in "'\"":
                logger.warning("%s starts or ends with a quote character, which counts as part of the key; remove the quotes if that is not intended", name)
        if not self.controller_key:
            logger.warning("CONTROLLER_KEY is not set: any connection may act as the controller")
        if self.require_client_key and not self.client_key:
            logger.warning("REQUIRE_CLIENT_KEY is on but CLIENT_KEY is not set: no client can connect")
        elif not self.client_key:
            logger.warning("CLIENT_KEY is not set: clients connect without a key")
        elif not self.require_client_key:
            logger.info("CLIENT_KEY is set but not required yet (REQUIRE_CLIENT_KEY=false)")
        if self.hold_api_keys:
            logger.info("Hold API enabled for: %s", ", ".join(sorted(self.hold_api_keys)))
        else:
            logger.info("Hold API disabled (HOLD_API_KEYS is not set)")
        for interface in self.wol_interfaces:
            if interface_exists(interface):
                logger.info("Wake-on-LAN packets also go out through %s", interface)
            else:
                logger.warning("WOL_INTERFACE names %s, but this machine has no such network interface: hold PCs behind it cannot be woken", interface)
        if self.wol_broadcasts:
            logger.info("Wake-on-LAN packets also go to %s", ", ".join(self.wol_broadcasts))
        if self.registry_path:
            logger.info("Hold PC list: %s", self.registry_path)
        if self.fleet_state_path:
            logger.info("Fleet settings: %s", self.fleet_state_path)
        if not self.registry_path:
            logger.warning("REGISTRY_PATH is not set: hold PCs are forgotten on restart and cannot be woken after one")
        if not self.fleet_state_path:
            logger.warning("Neither FLEET_STATE_PATH nor REGISTRY_PATH is set: the fleet settings (region, port spiking, sail stagger) go back to their defaults on restart")
