from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from typing import Any, Optional

import socketio
import uvicorn
from socketio.exceptions import ConnectionRefusedError as SocketConnectionRefused

from spiking_tool.client_identity import assign_display_name
from spiking_tool.fleet import FleetManager, SettingError
from spiking_tool.holds import Effect, HoldManager, client_key
from spiking_tool.json_file import read_json, write_json
from spiking_tool.logging_setup import setup_logging
from spiking_tool.registry import ClientRegistry
from spiking_tool.server_config import ServerConfig, keys_match
from spiking_tool.wol import DEFAULT_BROADCAST, send_magic_packet

logger = logging.getLogger(__name__)

# Outside bots connect here; everything else stays on the default namespace.
HOLD_NAMESPACE = "/hold"
HOLD_CAPABILITY = "hold"
TICK_SECONDS = 1.0
# Per API key: at most this many hold_request calls per window.
REQUEST_RATE_LIMIT = 20
REQUEST_RATE_WINDOW_SECONDS = 60.0
MAX_GAMERTAG_LENGTH = 64


def normalize_auth(auth: Any, sid: str) -> dict[str, Any]:
    """Turn whatever a connection sent as ``auth`` into a dict with ``name`` and ``type``."""
    if auth is None:
        return {"name": sid, "type": "client"}
    if isinstance(auth, str):
        if auth == "Controller":
            return {"name": "Controller", "type": "controller"}
        return {"name": auth, "type": "client"}
    if isinstance(auth, dict):
        parsed = dict(auth)
        parsed["name"] = str(auth.get("name") or sid)
        parsed["type"] = str(auth.get("type") or "client")
        return parsed
    return {"name": sid, "type": "client"}


def _owner_room(owner: str) -> str:
    return f"owner:{owner}"


class SpikingServer:
    class Client:
        def __init__(self, sid, name="", client_type="client", display_name="", key=""):
            self.sio = sid
            self.name = name
            self.type = client_type
            self.display_name = display_name or name
            # Pool key (lowercased gamertag) for clients that take part in holds, else "".
            self.key = key

    def __init__(self, config: ServerConfig | None = None, *, clock=time.time):
        self.config = config or ServerConfig()
        self._clock = clock
        self.sio = socketio.AsyncServer(async_mode="asgi")
        self.app = socketio.ASGIApp(
            self.sio,
            other_asgi_app=self._http_app,
            on_startup=self._on_startup,
            on_shutdown=self._on_shutdown,
        )
        self.clients = {}
        self.controller = None
        self.region = None
        # Last AFK payloads per client — replayed when the controller (re)connects.
        self._afk_state_cache: dict[str, dict] = {}
        self._afk_status_cache: dict[str, dict] = {}

        self.registry = ClientRegistry(self.config.registry_path)
        self.holds = HoldManager(self.config.timings)
        for entry in self.registry.entries():
            self.holds.register_known_client(
                entry.gamertag,
                name=entry.name,
                holds_enabled=entry.holds,
                wakeable=entry.wakeable,
                wake_problem=entry.wake_problem,
                setup_problem=entry.setup_problem,
            )
        self.holds.drain()
        # Pool key -> sid of the connection that currently speaks for that hold PC.
        self._pool_sids: dict[str, str] = {}
        self._effects: deque[Effect] = deque()
        self._flushing = False
        self._tick_task: Optional[asyncio.Task] = None
        self._hold_status_sent: dict[str, str] = {}
        self._request_times: dict[str, deque[float]] = {}

        # The spiking logic (settings, auto spike, desired port) runs here, controller or not.
        self.fleet = FleetManager()
        self.fleet.restore(read_json(self.config.fleet_state_path))
        self._fleet_saved = self.fleet.saved()
        self._fleet_pushed: Optional[dict[str, Any]] = None
        # Display names of clients the fleet was last told are busy with a hold.
        self._fleet_held: set[str] = set()

        self._register_handlers()
        self._register_hold_handlers()

    # ------------------------------------------------------------------ lookups

    def _game_clients(self) -> list["SpikingServer.Client"]:
        return [client for client in self.clients.values() if client.type == "client"]

    def _game_client_roster(self) -> list[str]:
        return [client.display_name for client in self._game_clients()]

    def _client_for_sid(self, sid: str) -> SpikingServer.Client | None:
        return self.clients.get(sid)

    def _display_name_for_sid(self, sid: str) -> str:
        client = self._client_for_sid(sid)
        return client.display_name if client else sid

    def _is_game_client(self, sid: str) -> bool:
        client = self._client_for_sid(sid)
        return client is not None and client.type == "client"

    def _pool_key_for_sid(self, sid: str) -> str:
        """Pool key of ``sid`` if it is the live connection of a hold PC, else ""."""
        client = self._client_for_sid(sid)
        if client is None or not client.key or self._pool_sids.get(client.key) != sid:
            return ""
        return client.key

    def _is_held(self, sid: str) -> bool:
        """True while a hold PC is working on a hold or cleaning up after one."""
        key = self._pool_key_for_sid(sid)
        if not key:
            return False
        pool_client = self.holds.clients.get(key)
        return pool_client is not None and pool_client.busy_hold is not None

    def _held_sids(self) -> list[str]:
        return [sid for sid in self._pool_sids.values() if self._is_held(sid)]

    def _sid_for_display_name(self, display_name: Any) -> Optional[str]:
        for sid, client in self.clients.items():
            if client.type == "client" and client.display_name == display_name:
                return sid
        return None

    def _pool_key_from_payload(self, data: Any) -> str:
        """Controller payloads name a hold PC by ``key`` or by display name in ``client``."""
        if not isinstance(data, dict):
            return ""
        key = data.get("key")
        if isinstance(key, str) and key in self.holds.clients:
            return key
        sid = self._sid_for_display_name(data.get("client"))
        return self._pool_key_for_sid(sid) if sid else ""

    # ------------------------------------------------------- controller pushes

    async def _notify_controller_roster(self) -> None:
        if self.controller:
            await self.sio.emit(
                "client_connect",
                data=self._game_client_roster(),
                room=self.controller,
            )

    async def _replay_afk_to_controller(self) -> None:
        if not self.controller:
            return
        connected = set(self._game_client_roster())
        for display_name, state in self._afk_state_cache.items():
            if display_name not in connected:
                continue
            await self.sio.emit(
                "afk_state",
                data={"client": display_name, **state},
                room=self.controller,
            )
        for display_name, status in self._afk_status_cache.items():
            if display_name not in connected:
                continue
            await self.sio.emit(
                "afk_status",
                data={"client": display_name, **status},
                room=self.controller,
            )

    async def _request_clients_session_sync(self) -> None:
        for client in self._game_clients():
            if self._is_held(client.sio):
                continue
            await self.sio.emit("request_session_sync", to=client.sio)

    async def _on_controller_ready(self) -> None:
        await self._notify_controller_roster()
        await self._push_fleet_state(force=True)
        await self._replay_afk_to_controller()
        await self._request_clients_session_sync()
        self._hold_status_sent.clear()
        await self._push_hold_state()

    def _hold_state_payload(self) -> dict[str, Any]:
        snapshot = self.holds.snapshot()
        for entry in snapshot["pool"]:
            sid = self._pool_sids.get(entry["key"])
            if sid:
                # Display names can shift ("PC" -> "PC (1)"); always send the live one.
                entry["name"] = self._display_name_for_sid(sid)
            stored = self.registry.get(entry["key"])
            entry["last_seen"] = stored.last_seen if stored else 0
            entry["version"] = stored.version if stored else ""
        for hold in snapshot["holds"]:
            sid = self._pool_sids.get(hold.get("client_key") or "")
            if sid:
                hold["client_name"] = self._display_name_for_sid(sid)
        snapshot["api_enabled"] = bool(self.config.hold_api_keys)
        return snapshot

    async def _push_hold_state(self) -> None:
        """Send the controller the hold overview, and a status line for each held client.

        A held client's own status and match reports are not forwarded (they would feed
        the fleet's port matching), so the server writes its status column instead.
        """
        if not self.controller:
            return
        await self.sio.emit("hold_state", data=self._hold_state_payload(), room=self.controller)

        wanted: dict[str, str] = {}
        for hold in self.holds.active_holds():
            sid = self._pool_sids.get(hold.client_key or "")
            if sid:
                wanted[sid] = f"Hold: {hold.message or hold.state}"
        for sid in self._held_sids():
            wanted.setdefault(sid, "Hold: cleaning up")

        for sid, status in wanted.items():
            if self._hold_status_sent.get(sid) == status:
                continue
            self._hold_status_sent[sid] = status
            await self.sio.emit(
                "update_status",
                data={"client": self._display_name_for_sid(sid), "status": status},
                room=self.controller,
            )
        for sid in [sid for sid in self._hold_status_sent if sid not in wanted]:
            del self._hold_status_sent[sid]

    def _cache_afk_state(self, display_name: str, data: dict) -> None:
        self._afk_state_cache[display_name] = {
            "enabled": bool(data.get("enabled")),
            "preserve_status": bool(data.get("preserve_status")),
        }

    def _cache_afk_status(self, display_name: str, data: dict) -> None:
        if data.get("type") == "clear":
            self._afk_status_cache.pop(display_name, None)
            return
        self._afk_status_cache[display_name] = dict(data)

    async def _forward_afk_state(self, display_name: str, data: dict) -> None:
        self._cache_afk_state(display_name, data)
        if not self.controller:
            return
        await self.sio.emit(
            "afk_state",
            data={"client": display_name, **data},
            room=self.controller,
        )

    async def _forward_afk_status(self, display_name: str, data: dict) -> None:
        self._cache_afk_status(display_name, data)
        if not self.controller:
            return
        await self.sio.emit(
            "afk_status",
            data={"client": display_name, **data},
            room=self.controller,
        )

    # -------------------------------------------------------- fleet plumbing

    async def _push_fleet_state(self, force: bool = False) -> None:
        """Send the controller the fleet settings and what the automation is doing, when that changed."""
        if not self.controller:
            return
        snapshot = self.fleet.snapshot()
        if force or snapshot != self._fleet_pushed:
            self._fleet_pushed = snapshot
            await self.sio.emit("fleet_state", data=snapshot, room=self.controller)

    async def _flush_fleet(self) -> None:
        """Send what the fleet logic decided, keep its settings saved and the controller up to date."""
        for command in self.fleet.drain():
            sid = self._sid_for_display_name(command.client)
            if sid is None:
                continue
            if self._is_held(sid):
                # Fleet actions never reach a held client; only "stop hold" ends a hold.
                logger.info("Not sending %s to %s: it is running a hold", command.event, command.client)
                continue
            await self.sio.emit(command.event, data=command.data, to=sid)
        saved = self.fleet.saved()
        if saved != self._fleet_saved:
            self._fleet_saved = saved
            await asyncio.to_thread(write_json, self.config.fleet_state_path, saved)
        await self._push_fleet_state()

    async def _sync_held_to_fleet(self) -> None:
        """Take held clients out of the fleet, and bring them back when their hold is over."""
        held = {self._display_name_for_sid(sid) for sid in self._held_sids()}
        released = self._fleet_held - held
        self._fleet_held = held
        self.fleet.set_held(held)
        for name in released:
            sid = self._sid_for_display_name(name)
            if sid:
                # Free again: let it report its real status and ship.
                await self.sio.emit("request_session_sync", to=sid)
        await self._flush_fleet()

    async def _apply_fleet_setting(self, name: Any, value: Any) -> dict[str, Any]:
        if not isinstance(name, str):
            return {"ok": False, "message": "no setting named"}
        before = self.fleet.snapshot()["settings"]
        try:
            self.fleet.set_setting(name, value)
        except SettingError as error:
            logger.info("Fleet setting %s refused: %s", name, error)
            # Put the controller's widgets back to what the server actually has.
            await self._push_fleet_state(force=True)
            return {"ok": False, "message": str(error)}
        if self.fleet.snapshot()["settings"] != before:
            logger.info("Fleet setting %s set to %r", name, value)
        await self._flush_fleet()
        return {"ok": True}

    # --------------------------------------------------------- hold plumbing

    async def _flush(self) -> None:
        """Perform what the hold logic queued, in order, one flusher at a time."""
        self._effects.extend(self.holds.drain())
        if self._flushing:
            return
        self._flushing = True
        try:
            while self._effects:
                effect = self._effects.popleft()
                try:
                    await self._perform(effect)
                except Exception:
                    logger.exception("Hold effect %s for %s failed", effect.kind, effect.target)
        finally:
            self._flushing = False

    async def _perform(self, effect: Effect) -> None:
        if effect.kind == "bot":
            await self.sio.emit(
                effect.event,
                data=effect.data,
                room=_owner_room(effect.target),
                namespace=HOLD_NAMESPACE,
            )
        elif effect.kind == "client":
            sid = self._pool_sids.get(effect.target)
            if sid:
                await self.sio.emit(effect.event, data=effect.data, to=sid)
        elif effect.kind == "wake":
            await self._wake(effect.target)
        elif effect.kind == "shutdown_pc":
            sid = self._pool_sids.get(effect.target)
            if sid:
                logger.info("Asking %s to shut its PC down (idle after a hold)", effect.target)
                await self.sio.emit("shutdown_pc", data={"reason": "idle_after_hold"}, to=sid)
        elif effect.kind == "controller":
            await self._sync_held_to_fleet()
            await self._push_hold_state()

    async def _wake(self, key: str) -> bool:
        entry = self.registry.get(key)
        if entry is None or not entry.mac:
            logger.warning("Cannot wake %s: no MAC address on record", key)
            return False
        # (broadcast address, interface). A broadcast does not leave its own network, so the
        # packet goes everywhere it might help: the PC's own subnet as the client reported
        # it, any address from WOL_BROADCAST, the server's own network, and every interface
        # from WOL_INTERFACE (the way into another VLAN).
        addresses = dict.fromkeys([entry.broadcast or DEFAULT_BROADCAST, *self.config.wol_broadcasts, DEFAULT_BROADCAST])
        routes = [(address, "") for address in addresses]
        routes += [(DEFAULT_BROADCAST, interface) for interface in self.config.wol_interfaces]
        sent: list[str] = []
        for broadcast, interface in routes:
            label = f"{broadcast} through {interface}" if interface else broadcast
            try:
                await asyncio.to_thread(
                    send_magic_packet,
                    entry.mac,
                    broadcast=broadcast,
                    port=self.config.wol_port,
                    repeats=self.config.wol_repeats,
                    **({"interface": interface} if interface else {}),
                )
                sent.append(label)
            except OSError as error:
                logger.warning("Wake-on-LAN packet for %s to %s failed: %s", key, label, error)
        if not sent:
            logger.error("No Wake-on-LAN packet could be sent for %s", key)
            return False
        logger.info("Sent Wake-on-LAN for %s (%s) to %s", key, entry.mac, "; ".join(sent))
        return True

    async def _tick_loop(self) -> None:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            try:
                self.holds.tick(self._clock())
                await self._flush()
            except Exception:
                logger.exception("Hold tick failed")

    async def _on_startup(self) -> None:
        self._tick_task = asyncio.create_task(self._tick_loop())

    async def _on_shutdown(self) -> None:
        if self._tick_task is not None:
            self._tick_task.cancel()
            self._tick_task = None

    async def _http_app(self, scope, receive, send) -> None:
        """Plain HTTP beside Socket.IO: only a health check for Docker and the proxy."""
        if scope["type"] != "http":
            return
        if scope["path"] == "/healthz":
            status = 200
            body = json.dumps(
                {
                    "status": "ok",
                    "clients": len(self._game_clients()),
                    "active_holds": len(self.holds.active_holds()),
                }
            ).encode("utf-8")
            content_type = b"application/json"
        else:
            status, body, content_type = 404, b"Not Found", b"text/plain"
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", content_type)]})
        await send({"type": "http.response.body", "body": body})

    # ------------------------------------------------------------ connections

    def _check_default_namespace_auth(self, parsed: dict[str, Any]) -> None:
        config = self.config
        provided = parsed.get("key")
        if parsed["type"] == "controller":
            if config.controller_key and not keys_match(provided, config.controller_key):
                logger.warning("Refused a controller connection: wrong or missing key")
                raise SocketConnectionRefused("invalid controller key")
            return
        if parsed["type"] != "client":
            logger.warning("Refused a connection of unknown type %r", parsed["type"])
            raise SocketConnectionRefused("unknown connection type")
        if provided:
            if not config.client_key or not keys_match(provided, config.client_key):
                logger.warning("Refused client %r: wrong key", parsed["name"])
                raise SocketConnectionRefused("invalid client key")
        elif config.require_client_key:
            logger.warning("Refused client %r: no key sent and REQUIRE_CLIENT_KEY is on", parsed["name"])
            raise SocketConnectionRefused("client key required")

    def _register_pool_client(self, sid: str, parsed: dict[str, Any], display_name: str) -> str:
        """Record a connecting client that sent a gamertag as a hold PC. Returns its pool key."""
        gamertag = parsed.get("gamertag")
        if not isinstance(gamertag, str) or not gamertag.strip() or len(gamertag) > MAX_GAMERTAG_LENGTH:
            return ""
        gamertag = gamertag.strip()
        key = client_key(gamertag)
        now = self._clock()
        capabilities = parsed.get("capabilities")
        capable = isinstance(capabilities, (list, tuple)) and HOLD_CAPABILITY in capabilities
        previous_sid = self._pool_sids.get(key)
        if previous_sid and previous_sid != sid and previous_sid in self.clients:
            logger.warning("Gamertag %s connected again; the newer connection replaces the old one", gamertag)
        entry = self.registry.record_connect(
            gamertag,
            name=parsed["name"],
            mac=str(parsed.get("mac") or ""),
            broadcast=str(parsed.get("broadcast") or ""),
            holds_default=bool(parsed.get("holds")),
            version=str(parsed.get("version") or ""),
            wake_problem=str(parsed.get("wol_problem") or "")[:200],
            setup_problem=str(parsed.get("setup_problem") or "")[:400],
            now=now,
        )
        if entry.wake_problem:
            logger.warning("%s reports a Wake-on-LAN problem: %s", display_name, entry.wake_problem)
        if entry.setup_problem:
            logger.warning("%s is not ready to run unattended: %s", display_name, entry.setup_problem)
        self._pool_sids[key] = sid
        hold_status = parsed.get("hold")
        self.holds.client_online(
            gamertag,
            name=display_name,
            capable=capable,
            holds_enabled=entry.holds,
            healthy=parsed.get("display_ok", True) is not False,
            afk_enabled=bool(parsed.get("afk")),
            wakeable=entry.wakeable,
            wake_problem=entry.wake_problem,
            setup_problem=entry.setup_problem,
            display_problem=str(parsed.get("display_problem") or "")[:200],
            now=now,
            hold_status=hold_status if isinstance(hold_status, dict) else None,
        )
        return key

    def _register_handlers(self) -> None:
        @self.sio.event
        async def connect(sid, environ, auth):
            del environ
            parsed = normalize_auth(auth, sid)
            self._check_default_namespace_auth(parsed)
            if parsed["type"] == "controller":
                self.clients[sid] = SpikingServer.Client(sid, parsed["name"], parsed["type"], parsed["name"])
                self.controller = sid
            else:
                existing = self._game_clients()
                display_name = assign_display_name(existing, parsed["name"])
                client = SpikingServer.Client(sid, parsed["name"], parsed["type"], display_name)
                self.clients[sid] = client
                client.key = self._register_pool_client(sid, parsed, display_name)
                await self.sio.emit(
                    "client_identity",
                    {"display_name": display_name},
                    to=sid,
                )
                # The fleet gives a free client the current region and port spike setting.
                self.fleet.add_client(display_name, held=self._is_held(sid))
            await self.sio.enter_room(sid, self.clients[sid].type)
            if parsed["type"] == "client":
                logger.info("Client connected: %s (auth name=%s)", display_name, parsed["name"])
            elif parsed["type"] == "controller":
                logger.info("Controller connected")
            if parsed["type"] == "controller":
                await self._on_controller_ready()
            else:
                await self._notify_controller_roster()
                await self._flush()
                await self._sync_held_to_fleet()

        @self.sio.event
        async def disconnect(sid):
            if sid not in self.clients:
                return
            client = self.clients[sid]
            if client.type == "client":
                logger.info("Client disconnected: %s", client.display_name)
                self._afk_state_cache.pop(client.display_name, None)
                self._afk_status_cache.pop(client.display_name, None)
                self.fleet.remove_client(client.display_name)
            elif client.type == "controller":
                logger.info("Controller disconnected")
            if sid == self.controller:
                self.controller = None
            pool_key = self._pool_key_for_sid(sid)
            del self.clients[sid]
            self._hold_status_sent.pop(sid, None)
            if pool_key:
                del self._pool_sids[pool_key]
                now = self._clock()
                self.registry.touch(pool_key, now)
                self.holds.client_offline(pool_key, now)
            if self.controller:
                await self.sio.emit(
                    "client_disconnect",
                    data=self._game_client_roster(),
                    room=self.controller,
                )
            await self._flush()
            await self._sync_held_to_fleet()

        @self.sio.event
        async def join(sid, data):
            if not self._is_game_client(sid) or not isinstance(data, dict):
                return
            game = f"{data['game_ip']}:{data['game_port']}"
            management = f"{data['management_ip']}:{data['management_port']}"
            client_name = self._display_name_for_sid(sid)
            logger.info(
                "Join from %s: game=%s management=%s",
                client_name,
                game,
                management,
            )
            if self._is_held(sid):
                # A held client's server must not count toward the fleet's port matching.
                return
            self.fleet.report_status(client_name, data["management_port"], data)
            if self.controller:
                await self.sio.emit(
                    "update_status",
                    data={
                        "client": client_name,
                        "status": data["management_port"],
                        "match": data,
                    },
                    room=self.controller,
                )
            await self._flush_fleet()

        @self.sio.event
        async def region(sid, data):
            # Clients also send this when they re-sync, but the fleet's region is the server's
            # setting: only the controller changes it, and the fleet tells the clients.
            if sid != self.controller:
                return
            await self._apply_fleet_setting("region", data)

        @self.sio.event
        async def portspiking(sid, data):
            if sid != self.controller:
                return
            await self._apply_fleet_setting("portspike", data)

        @self.sio.event
        async def set_fleet_setting(sid, data):
            """Controller: change one fleet setting, ``{"name": ..., "value": ...}``."""
            if sid != self.controller or not isinstance(data, dict):
                return {"ok": False, "message": "not allowed"}
            return await self._apply_fleet_setting(data.get("name"), data.get("value"))

        @self.sio.event
        async def set_client_active(sid, data):
            """Controller: tick or untick a client in the "Active" column."""
            if sid != self.controller or not isinstance(data, dict):
                return
            name = data.get("client")
            if isinstance(name, str) and isinstance(data.get("active"), bool):
                self.fleet.set_active(name, data["active"])
                await self._flush_fleet()

        @self.sio.event
        async def request_fleet_state(sid, data=None):
            del data
            if sid == self.controller:
                await self._push_fleet_state(force=True)

        @self.sio.event
        async def change_ship(sid, data):
            if sid != self.controller:
                return
            await self.sio.emit("client_ship", data=data, skip_sid=self._held_sids())

        @self.sio.event
        async def ship_state(sid, data):
            if not self._is_game_client(sid) or not isinstance(data, dict):
                return
            client = self._display_name_for_sid(sid)
            ship_type = data.get("ship_type", "Brigantine")
            # The fleet staggers the sail by ship type.
            self.fleet.set_ship(client, ship_type)
            if not self.controller:
                return
            await self.sio.emit(
                "client_ship_state",
                data={"client": client, "ship_type": ship_type},
                room=self.controller,
            )

        @self.sio.event
        async def client_event(sid, data):
            if sid != self.controller:
                logger.warning("client_event ignored: sender %s is not the controller", sid)
                return
            if not isinstance(data, dict) or not isinstance(data.get("event"), str):
                return
            event = data["event"]
            # No "clients" means the whole fleet: every active client that is not holding.
            targets = data.get("clients")
            if targets is not None and not isinstance(targets, (list, tuple)):
                return
            # A sail without a delay is staggered by the fleet; older controllers send their own.
            delay = data.get("sail_delay_seconds")
            if isinstance(delay, bool) or not isinstance(delay, (int, float)):
                delay = None
            for name in targets or []:
                held_sid = self._sid_for_display_name(name)
                if held_sid and self._is_held(held_sid):
                    # Fleet actions never reach a held client; only "stop hold" ends a hold.
                    logger.info("Not sending %s to %s: it is running a hold", event, name)
            self.fleet.manual_event(event, targets, sail_delay=delay if event == "sail" else None)
            await self._flush_fleet()

        @self.sio.event
        async def request_roster(sid, data=None):
            del data
            if sid != self.controller:
                return
            await self._notify_controller_roster()
            await self._push_fleet_state(force=True)
            await self._replay_afk_to_controller()
            self._hold_status_sent.clear()
            await self._push_hold_state()

        @self.sio.event
        async def kill_client(sid, data):
            if sid != self.controller:
                logger.warning("kill_client ignored: sender %s is not the controller", sid)
                return
            if not isinstance(data, dict):
                logger.warning("kill_client ignored: invalid payload %r", data)
                return
            targets = set(data.get("clients", []))
            if not targets:
                logger.warning("kill_client ignored: no targets in %r", data)
                return
            for client_sid, client in list(self.clients.items()):
                if client.type == "client" and client.display_name in targets:
                    pool_key = self._pool_key_for_sid(client_sid)
                    if pool_key and self.holds.operator_stop(key=pool_key, now=self._clock()):
                        logger.info("Kill of %s ends its hold", client.display_name)
                        # The bot and the client hear the hold ended before the client exits.
                        await self._flush()
                    logger.info("Sending shutdown_client to %s", client.display_name)
                    await self.sio.emit("shutdown_client", to=client_sid)

        @self.sio.event
        async def afk_status(sid, data):
            if not self._is_game_client(sid):
                return
            client = self._display_name_for_sid(sid)
            if isinstance(data, dict):
                await self._forward_afk_status(client, data)
            else:
                await self._forward_afk_status(
                    client,
                    {"type": "text", "message": str(data)},
                )

        @self.sio.event
        async def afk_state(sid, data):
            if not self._is_game_client(sid) or not isinstance(data, dict):
                return
            client = self._display_name_for_sid(sid)
            pool_key = self._pool_key_for_sid(sid)
            if pool_key:
                self.holds.update_client(pool_key, afk_enabled=bool(data.get("enabled")))
            await self._forward_afk_state(client, data)
            await self._flush()

        @self.sio.event
        async def set_anti_afk(sid, data):
            if sid != self.controller:
                return
            if not isinstance(data, dict):
                return
            target = data.get("client")
            enabled = bool(data.get("enabled"))
            for client_sid, client in list(self.clients.items()):
                if client.type == "client" and client.display_name == target:
                    if self._is_held(client_sid):
                        # The hold owns anti-AFK on this client; switching it off ends the hold.
                        if not enabled:
                            self.holds.operator_stop(key=client.key, now=self._clock())
                            await self._flush()
                        return
                    await self.sio.emit(
                        "anti_afk",
                        {"enabled": enabled},
                        to=client_sid,
                    )
                    return

        @self.sio.event
        async def update_status(sid, data):
            if not self._is_game_client(sid) or self._is_held(sid):
                return
            client = self._display_name_for_sid(sid)
            if isinstance(data, dict) and "status" in data:
                payload = {"client": client, "status": data["status"]}
                if data.get("match") is not None:
                    payload["match"] = data["match"]
            else:
                payload = {"client": client, "status": data}
            # The fleet automation acts on reports whether or not a controller is watching.
            self.fleet.report_status(client, payload["status"], payload.get("match"))
            if self.controller:
                await self.sio.emit(
                    "update_status",
                    data=payload,
                    room=self.controller,
                )
            await self._flush_fleet()

        @self.sio.event
        async def client_metric(sid, data):
            if not self.controller or not self._is_game_client(sid) or not isinstance(data, dict):
                return
            client = self._display_name_for_sid(sid)
            await self.sio.emit(
                "client_metric",
                data={"client": client, **data},
                room=self.controller,
            )

        @self.sio.event
        async def invite_request(sid, data):
            if sid != self.controller:
                return
            await self.sio.emit("invite_request", data=data, skip_sid=self._held_sids())

        @self.sio.event
        async def client_log(sid, data):
            if not self.controller:
                return
            if not self._is_game_client(sid) or not isinstance(data, dict):
                return
            client = self._display_name_for_sid(sid)
            await self.sio.emit(
                "client_log",
                data={
                    "client": client,
                    "message": data.get("message", ""),
                    "level": data.get("level", "INFO"),
                },
                room=self.controller,
            )

        # ---- hold PCs report in

        @self.sio.event
        async def hold_progress(sid, data):
            pool_key = self._pool_key_for_sid(sid)
            if not pool_key or not isinstance(data, dict):
                return
            hold_id = data.get("hold_id")
            phase = data.get("phase")
            if not isinstance(hold_id, str) or not isinstance(phase, str):
                return
            self.holds.client_progress(pool_key, hold_id, phase, data, self._clock())
            await self._flush()

        @self.sio.event
        async def display_health(sid, data):
            pool_key = self._pool_key_for_sid(sid)
            if not pool_key or not isinstance(data, dict):
                return
            healthy = bool(data.get("ok"))
            problem = str(data.get("message") or "")[:200]
            if not healthy:
                logger.warning("%s reports a display problem: %s", self._display_name_for_sid(sid), problem)
            self.holds.update_client(pool_key, healthy=healthy, display_problem=problem)
            await self._flush()

        # ---- the controller manages holds and hold PCs

        @self.sio.event
        async def request_hold_state(sid, data=None):
            del data
            if sid != self.controller:
                return
            self._hold_status_sent.clear()
            await self._push_hold_state()

        @self.sio.event
        async def stop_hold(sid, data):
            if sid != self.controller or not isinstance(data, dict):
                return
            hold_id = data.get("hold_id")
            stopped = self.holds.operator_stop(
                hold_id=hold_id if isinstance(hold_id, str) else None,
                key=self._pool_key_from_payload(data) or None,
                now=self._clock(),
            )
            if stopped:
                logger.info("Controller stopped a hold (%s)", hold_id or data.get("client") or data.get("key"))
            await self._flush()

        @self.sio.event
        async def set_holds_enabled(sid, data):
            if sid != self.controller:
                return
            pool_key = self._pool_key_from_payload(data)
            if not pool_key:
                return
            enabled = bool(data.get("enabled"))
            self.registry.set_holds(pool_key, enabled)
            self.holds.update_client(pool_key, holds_enabled=enabled)
            logger.info("Holds %s for %s", "enabled" if enabled else "disabled", pool_key)
            await self._flush()

        @self.sio.event
        async def clear_attention(sid, data):
            if sid != self.controller:
                return
            pool_key = self._pool_key_from_payload(data)
            if pool_key:
                self.holds.clear_attention(pool_key)
                await self._flush()

        @self.sio.event
        async def wake_client(sid, data):
            if sid != self.controller:
                return
            pool_key = self._pool_key_from_payload(data)
            if not pool_key:
                return
            # A PC Max wakes himself is left running; only PCs woken for a hold shut down again.
            delay = self.holds.manual_wake(pool_key, self._clock())
            if delay > 0:
                logger.info("Waking %s in %.0f seconds: it disconnected a moment ago and may still be shutting down", pool_key, delay)
            await self._flush()

        @self.sio.event
        async def shutdown_client_pc(sid, data):
            if sid != self.controller:
                return
            pool_key = self._pool_key_from_payload(data)
            target_sid = self._pool_sids.get(pool_key) if pool_key else None
            if not target_sid:
                return
            if self._is_held(target_sid):
                logger.info("Not shutting %s down: it is running a hold", pool_key)
                return
            logger.info("Controller asked %s to shut its PC down", pool_key)
            await self.sio.emit("shutdown_pc", data={"reason": "controller"}, to=target_sid)

        @self.sio.event
        async def forget_hold_pc(sid, data):
            if sid != self.controller:
                return
            pool_key = self._pool_key_from_payload(data)
            if pool_key and self.holds.forget_client(pool_key):
                self.registry.forget(pool_key)
                logger.info("Forgot hold PC %s", pool_key)
            await self._flush()

    # --------------------------------------------------- the outside bot's API

    def _rate_limited(self, owner: str) -> bool:
        now = time.monotonic()
        times = self._request_times.setdefault(owner, deque())
        while times and now - times[0] > REQUEST_RATE_WINDOW_SECONDS:
            times.popleft()
        if len(times) >= REQUEST_RATE_LIMIT:
            return True
        times.append(now)
        return False

    async def _hold_owner(self, sid: str) -> Optional[str]:
        try:
            session = await self.sio.get_session(sid, namespace=HOLD_NAMESPACE)
        except KeyError:
            return None
        owner = session.get("owner") if isinstance(session, dict) else None
        return owner if isinstance(owner, str) else None

    def _register_hold_handlers(self) -> None:
        namespace = HOLD_NAMESPACE

        @self.sio.on("connect", namespace=namespace)
        async def hold_connect(sid, environ, auth):
            del environ
            api_key = auth.get("api_key") if isinstance(auth, dict) else None
            owner = self.config.owner_for_api_key(api_key)
            if owner is None:
                logger.warning("Refused a hold API connection: wrong or missing API key")
                raise SocketConnectionRefused("invalid api key")
            await self.sio.save_session(sid, {"owner": owner}, namespace=namespace)
            await self.sio.enter_room(sid, _owner_room(owner), namespace=namespace)
            logger.info("Hold API connected: %s", owner)

        @self.sio.on("disconnect", namespace=namespace)
        async def hold_disconnect(sid):
            owner = await self._hold_owner(sid)
            # Holds deliberately outlive the bot's connection; it re-syncs when it returns.
            logger.info("Hold API disconnected: %s", owner or sid)

        @self.sio.on("hold_request", namespace=namespace)
        async def hold_request(sid, data=None):
            owner = await self._hold_owner(sid)
            if owner is None:
                return {"accepted": False, "reason": "unauthorized"}
            if not isinstance(data, dict):
                return {"accepted": False, "reason": "invalid_request", "message": "payload must be an object"}
            if self._rate_limited(owner):
                return {"accepted": False, "reason": "rate_limited", "message": "too many requests, slow down"}
            ack = self.holds.request(owner, data.get("request_id"), data.get("for"), self._clock())
            if ack.get("accepted") and not ack.get("duplicate"):
                logger.info("Hold %s requested by %s for %s", data.get("request_id"), owner, data.get("for"))
            elif not ack.get("accepted"):
                logger.info("Hold request from %s refused: %s", owner, ack.get("reason"))
            await self._flush()
            return ack

        @self.sio.on("hold_release", namespace=namespace)
        async def hold_release(sid, data=None):
            owner = await self._hold_owner(sid)
            if owner is None:
                return {"ok": False, "reason": "unauthorized"}
            request_id = data.get("request_id") if isinstance(data, dict) else None
            ack = self.holds.release(owner, request_id, self._clock())
            await self._flush()
            return ack

        @self.sio.on("hold_sync", namespace=namespace)
        async def hold_sync(sid, data=None):
            del data
            owner = await self._hold_owner(sid)
            if owner is None:
                return {"ok": False, "reason": "unauthorized"}
            return {"ok": True, "holds": self.holds.sync(owner)}

    def run(self):
        self.config.log_summary()
        # Connections are logged above; per-request access lines (health checks, polling) are noise.
        uvicorn.run(self.app, host=self.config.host, port=self.config.port, access_log=False)


if __name__ == "__main__":
    setup_logging()
    server = SpikingServer(ServerConfig.from_env().with_writable_paths())
    logger.info("Starting spiking server")
    server.run()
