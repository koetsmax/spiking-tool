"""End-to-end tests: the real server on a local port with fake controller, clients and bot."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
import urllib.request
from typing import Any, Callable, Optional
from unittest import mock

import socketio
import uvicorn

import server as server_module
from spiking_tool.holds import HoldTimings
from spiking_tool.server_config import ServerConfig

BOT_KEY = "bot-key-0123456789abcdef"
OTHER_BOT_KEY = "other-key-0123456789abcdef"
CONTROLLER_KEY = "controller-key-for-tests"
CLIENT_KEY = "client-key-for-tests"
FAST = HoldTimings(
    max_boot_attempts=3,
    wake_timeout=5,
    boot_timeout=5,
    pre_gamertag_deadline=20,
    invite_window=5,
    join_timeout=5,
    reconnect_grace=0.4,
    cleanup_timeout=5,
    max_holds_per_owner=2,
    shutdown_after_hold=0,
    wake_grace=0,
)


class Peer:
    """A Socket.IO connection that remembers every event it receives."""

    def __init__(self, namespace: str = "/") -> None:
        self.namespace = namespace
        self.sio = socketio.AsyncClient(reconnection=False)
        self.events: list[tuple[str, Any]] = []
        self._changed = asyncio.Event()

        @self.sio.on("*", namespace=namespace)
        async def record(event, *args):
            self.events.append((event, args[0] if args else None))
            self._changed.set()

    async def connect(self, url: str, auth: Any) -> "Peer":
        await self.sio.connect(url, auth=auth, namespaces=[self.namespace], wait_timeout=5)
        return self

    async def close(self) -> None:
        if self.sio.connected:
            await self.sio.disconnect()

    async def emit(self, event: str, data: Any = None) -> None:
        await self.sio.emit(event, data, namespace=self.namespace)

    async def call(self, event: str, data: Any = None) -> Any:
        return await self.sio.call(event, data, namespace=self.namespace, timeout=5)

    def received(self, event: str) -> list[Any]:
        return [data for name, data in self.events if name == event]

    async def wait_for(self, event: str, where: Optional[Callable[[Any], bool]] = None, timeout: float = 5.0) -> Any:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            for data in self.received(event):
                if where is None or where(data):
                    return data
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise AssertionError(f"no {event!r} matching the condition; got {self.events!r}")
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), remaining)
            except asyncio.TimeoutError:
                pass


def hold_client_auth(gamertag: str, name: str, **extra) -> dict:
    auth = {
        "name": name,
        "type": "client",
        "key": CLIENT_KEY,
        "gamertag": gamertag,
        "version": "3.6.0",
        "capabilities": ["hold"],
        "mac": "aa:bb:cc:dd:ee:01",
        "broadcast": "192.168.1.255",
        "holds": True,
        "display_ok": True,
        "afk": False,
        "hold": None,
    }
    auth.update(extra)
    return auth


class ServerTestCase(unittest.IsolatedAsyncioTestCase):
    config_overrides: dict = {}

    async def asyncSetUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.registry_path = os.path.join(self.folder.name, "clients.json")
        self.peers: list[Peer] = []
        patcher = mock.patch.object(server_module, "TICK_SECONDS", 0.05)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.wake_calls: list[tuple] = []

        def fake_wake(mac, **options):
            self.wake_calls.append((mac, options))

        wake_patcher = mock.patch.object(server_module, "send_magic_packet", fake_wake)
        wake_patcher.start()
        self.addCleanup(wake_patcher.stop)
        await self.start_server()

    def make_config(self) -> ServerConfig:
        options = dict(
            host="127.0.0.1",
            port=0,
            controller_key=CONTROLLER_KEY,
            client_key=CLIENT_KEY,
            require_client_key=True,
            hold_api_keys={"bot": BOT_KEY, "other": OTHER_BOT_KEY},
            registry_path=self.registry_path,
            fleet_state_path=os.path.join(self.folder.name, "fleet.json"),
            timings=FAST,
        )
        options.update(self.config_overrides)
        return ServerConfig(**options)

    async def start_server(self) -> None:
        self.server = server_module.SpikingServer(self.make_config())
        self.uvicorn = uvicorn.Server(uvicorn.Config(self.server.app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
        self.serve_task = asyncio.create_task(self.uvicorn.serve())
        for _ in range(200):
            if self.uvicorn.started:
                break
            await asyncio.sleep(0.01)
        self.assertTrue(self.uvicorn.started)
        port = self.uvicorn.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"

    async def stop_server(self) -> None:
        self.uvicorn.should_exit = True
        await asyncio.wait_for(self.serve_task, 10)

    async def asyncTearDown(self) -> None:
        for peer in self.peers:
            await peer.close()
        await self.stop_server()

    async def peer(self, auth: Any, namespace: str = "/") -> Peer:
        peer = Peer(namespace)
        self.peers.append(peer)
        return await peer.connect(self.url, auth)

    async def controller(self) -> Peer:
        return await self.peer({"name": "Controller", "type": "controller", "key": CONTROLLER_KEY})

    async def hold_pc(self, gamertag: str = "HoldOne", name: str = "PC-1", **extra) -> Peer:
        return await self.peer(hold_client_auth(gamertag, name, **extra))

    async def bot(self, key: str = BOT_KEY) -> Peer:
        return await self.peer({"api_key": key}, namespace="/hold")

    async def settle(self, seconds: float = 0.25) -> None:
        await asyncio.sleep(seconds)

    async def reach_holding(self, bot: Peer, pc: Peer, request_id: str = "r1", gamertag: str = "HoldOne") -> str:
        ack = await bot.call("hold_request", {"request_id": request_id, "for": {"player": "Dana"}})
        self.assertTrue(ack["accepted"], ack)
        start = await pc.wait_for("hold_start", lambda data: data["request_id"] == request_id)
        hold_id = start["hold_id"]
        await pc.emit("hold_progress", {"hold_id": hold_id, "phase": "ready", "gamertag": gamertag})
        await bot.wait_for("hold_update", lambda data: data["request_id"] == request_id and data["state"] == "ready_for_invite")
        await pc.emit("hold_progress", {"hold_id": hold_id, "phase": "joining"})
        await pc.emit("hold_progress", {"hold_id": hold_id, "phase": "holding"})
        await bot.wait_for("hold_update", lambda data: data["request_id"] == request_id and data["state"] == "holding")
        return hold_id


class HoldApiTests(ServerTestCase):
    async def test_full_hold_from_request_to_release(self) -> None:
        controller = await self.controller()
        pc = await self.hold_pc()
        bot = await self.bot()

        ack = await bot.call("hold_request", {"request_id": "r1", "for": {"player": "Dana", "ship": "Brig 4"}})
        self.assertEqual((ack["accepted"], ack["state"], ack["request_id"]), (True, "booting", "r1"))
        self.assertNotIn("gamertag", ack)

        start = await pc.wait_for("hold_start")
        self.assertEqual((start["hold_id"], start["owner"], start["for"]), ("bot:r1", "bot", {"player": "Dana", "ship": "Brig 4"}))
        self.assertEqual(start["invite_window"], FAST.invite_window)

        await pc.emit("hold_progress", {"hold_id": "bot:r1", "phase": "booting", "message": "Starting the game"})
        await bot.wait_for("hold_update", lambda data: data["message"] == "Starting the game")

        await pc.emit("hold_progress", {"hold_id": "bot:r1", "phase": "ready", "gamertag": "HoldOne"})
        ready = await bot.wait_for("hold_update", lambda data: data["state"] == "ready_for_invite")
        self.assertEqual(ready["gamertag"], "HoldOne")
        self.assertIn("invite_deadline_at", ready)

        await pc.emit("hold_progress", {"hold_id": "bot:r1", "phase": "joining"})
        await bot.wait_for("hold_update", lambda data: data["state"] == "joining")
        await pc.emit("hold_progress", {"hold_id": "bot:r1", "phase": "holding"})
        await bot.wait_for("hold_update", lambda data: data["state"] == "holding")

        state = await controller.wait_for("hold_state", lambda data: data["holds"] and data["holds"][0]["state"] == "holding")
        self.assertEqual((state["holds"][0]["client_name"], state["holds"][0]["for"]["player"]), ("PC-1", "Dana"))
        self.assertTrue(state["api_enabled"])
        await controller.wait_for("update_status", lambda data: data["client"] == "PC-1" and str(data["status"]).startswith("Hold: "))

        sync = await bot.call("hold_sync")
        self.assertEqual([(hold["request_id"], hold["state"]) for hold in sync["holds"]], [("r1", "holding")])

        release = await bot.call("hold_release", {"request_id": "r1"})
        self.assertEqual((release["ok"], release["state"], release["reason"]), (True, "done", "released"))
        end = await pc.wait_for("hold_end")
        self.assertEqual(end, {"hold_id": "bot:r1", "reason": "released"})
        await bot.wait_for("hold_update", lambda data: data["state"] == "done")

        # Still cleaning up: not available yet.
        busy = await bot.call("hold_request", {"request_id": "r2", "for": "next"})
        self.assertEqual(busy["reason"], "no_free_client")
        await pc.emit("hold_progress", {"hold_id": "bot:r1", "phase": "released"})
        await pc.wait_for("request_session_sync")
        again = await bot.call("hold_request", {"request_id": "r2", "for": "next"})
        self.assertTrue(again["accepted"], again)

        states = [data["state"] for data in bot.received("hold_update") if data["request_id"] == "r1"]
        self.assertEqual([state for index, state in enumerate(states) if index == 0 or states[index - 1] != state], ["booting", "ready_for_invite", "joining", "holding", "done"])

    async def test_bad_requests_get_an_answer(self) -> None:
        await self.hold_pc()
        bot = await self.bot()
        self.assertEqual((await bot.call("hold_request", "nonsense"))["reason"], "invalid_request")
        self.assertEqual((await bot.call("hold_request", {"for": "x"}))["reason"], "invalid_request")
        self.assertEqual((await bot.call("hold_request", {"request_id": "r1"}))["reason"], "invalid_request")
        self.assertEqual(await bot.call("hold_release", {"request_id": "never-made"}), {"ok": False, "reason": "unknown_request"})
        self.assertEqual(await bot.call("hold_release", None), {"ok": False, "reason": "unknown_request"})

    async def test_owners_are_isolated(self) -> None:
        pc = await self.hold_pc()
        bot = await self.bot()
        other = await self.bot(OTHER_BOT_KEY)
        await self.reach_holding(bot, pc)
        await self.settle()
        self.assertEqual(other.received("hold_update"), [])
        self.assertEqual((await other.call("hold_sync"))["holds"], [])
        self.assertEqual(await other.call("hold_release", {"request_id": "r1"}), {"ok": False, "reason": "unknown_request"})
        self.assertEqual((await bot.call("hold_sync"))["holds"][0]["state"], "holding")

    async def test_hold_survives_the_bot_disconnecting(self) -> None:
        pc = await self.hold_pc()
        bot = await self.bot()
        await self.reach_holding(bot, pc)
        await bot.close()
        await self.settle(0.6)
        self.assertEqual(pc.received("hold_end"), [])
        returned = await self.bot()
        self.assertEqual([(hold["request_id"], hold["state"]) for hold in (await returned.call("hold_sync"))["holds"]], [("r1", "holding")])

    async def test_request_rate_limit(self) -> None:
        bot = await self.bot()
        with mock.patch.object(server_module, "REQUEST_RATE_LIMIT", 3):
            reasons = [(await bot.call("hold_request", {"request_id": f"r{index}", "for": "x"}))["reason"] for index in range(5)]
        self.assertEqual(reasons, ["no_free_client"] * 3 + ["rate_limited"] * 2)

    async def test_boot_failure_moves_to_the_second_pc(self) -> None:
        first = await self.hold_pc("Alpha", "PC-A")
        second = await self.hold_pc("Bravo", "PC-B", mac="aa:bb:cc:dd:ee:02")
        bot = await self.bot()
        ack = await bot.call("hold_request", {"request_id": "r1", "for": "x"})
        self.assertTrue(ack["accepted"])
        await first.wait_for("hold_start")
        await first.emit("hold_progress", {"hold_id": "bot:r1", "phase": "failed", "message": "game did not start"})
        await second.wait_for("hold_start")
        update = await bot.wait_for("hold_update", lambda data: data["attempt"] == 2)
        self.assertEqual(update["state"], "booting")

    async def test_client_dropping_out_fails_the_hold(self) -> None:
        pc = await self.hold_pc()
        bot = await self.bot()
        await self.reach_holding(bot, pc)
        await pc.close()
        failed = await bot.wait_for("hold_update", lambda data: data["state"] == "failed")
        self.assertEqual(failed["reason"], "client_disconnected")

    async def test_invite_window_times_out(self) -> None:
        self.server.holds.timings = HoldTimings(**{**FAST.__dict__, "invite_window": 0.3})
        pc = await self.hold_pc()
        bot = await self.bot()
        await bot.call("hold_request", {"request_id": "r1", "for": "x"})
        await pc.wait_for("hold_start")
        await pc.emit("hold_progress", {"hold_id": "bot:r1", "phase": "ready", "gamertag": "HoldOne"})
        failed = await bot.wait_for("hold_update", lambda data: data["state"] == "failed")
        self.assertEqual(failed["reason"], "invite_timeout")
        self.assertEqual((await pc.wait_for("hold_end"))["reason"], "invite_timeout")


class AuthTests(ServerTestCase):
    async def assert_refused(self, auth: Any, namespace: str = "/") -> None:
        peer = Peer(namespace)
        self.peers.append(peer)
        with self.assertRaises(socketio.exceptions.ConnectionError):
            await peer.connect(self.url, auth)

    async def test_hold_api_needs_a_valid_key(self) -> None:
        await self.assert_refused({"api_key": "wrong-key-0123456789"}, "/hold")
        await self.assert_refused({}, "/hold")
        await self.assert_refused(None, "/hold")
        await self.assert_refused({"api_key": ["not", "a", "string"]}, "/hold")
        await self.assert_refused({"api_key": CONTROLLER_KEY}, "/hold")

    async def test_bot_key_opens_nothing_on_the_default_namespace(self) -> None:
        await self.assert_refused({"name": "Controller", "type": "controller", "key": BOT_KEY})
        await self.assert_refused({"name": "x", "type": "client", "key": BOT_KEY})
        await self.assert_refused({"api_key": BOT_KEY})

    async def test_controller_and_client_keys_are_checked(self) -> None:
        await self.assert_refused("Controller")
        await self.assert_refused({"name": "Controller", "type": "controller"})
        await self.assert_refused({"name": "Controller", "type": "controller", "key": CLIENT_KEY})
        await self.assert_refused({"name": "PC", "type": "client"})
        await self.assert_refused({"name": "PC", "type": "client", "key": "nope"})
        await self.assert_refused("PC")
        await self.assert_refused({"name": "x", "type": "admin", "key": CONTROLLER_KEY})

    async def test_hold_api_is_closed_when_no_keys_are_configured(self) -> None:
        await self.stop_server()
        self.config_overrides = {"hold_api_keys": {}}
        await self.start_server()
        await self.assert_refused({"api_key": BOT_KEY}, "/hold")
        await self.assert_refused({"api_key": ""}, "/hold")

    async def test_only_the_controller_can_send_commands(self) -> None:
        controller = await self.controller()
        sneaky = await self.hold_pc("Sneaky", "PC-S")
        victim = await self.hold_pc("Victim", "PC-V", mac="aa:bb:cc:dd:ee:02")
        await sneaky.emit("client_event", {"event": "kill_game", "clients": ["PC-V"]})
        await sneaky.emit("kill_client", {"clients": ["PC-V"]})
        await sneaky.emit("set_anti_afk", {"client": "PC-V", "enabled": True})
        await sneaky.emit("change_ship", {"client": "PC-V", "ship_type": "Sloop"})
        await sneaky.emit("invite_request", {"clients": "PC-V", "person_to_invite": "x"})
        await sneaky.emit("stop_hold", {"client": "PC-V"})
        await sneaky.emit("set_holds_enabled", {"client": "PC-V", "enabled": False})
        await sneaky.emit("shutdown_client_pc", {"client": "PC-V"})
        await sneaky.emit("wake_client", {"client": "PC-V"})
        await sneaky.emit("forget_hold_pc", {"key": "victim"})
        await self.settle()
        for event in ("kill_game", "shutdown_client", "anti_afk", "client_ship", "invite_request", "shutdown_pc"):
            self.assertEqual(victim.received(event), [], event)
        self.assertEqual(self.wake_calls, [])
        self.assertTrue(self.server.holds.clients["victim"].holds_enabled)
        # The controller itself still can.
        await controller.emit("client_event", {"event": "kill_game", "clients": ["PC-V"]})
        self.assertEqual(await victim.wait_for("kill_game"), ["PC-V"])


class RolloutCompatibilityTests(ServerTestCase):
    """With no keys set the server behaves as it does today, for today's clients."""

    config_overrides = {"controller_key": "", "client_key": "", "require_client_key": False}

    async def test_old_style_connections_still_work(self) -> None:
        controller = await self.peer({"name": "Controller", "type": "controller"})
        client = await self.peer({"name": "PC-Old", "type": "client"})
        roster = await controller.wait_for("client_connect", lambda data: "PC-Old" in data)
        self.assertEqual(roster, ["PC-Old"])
        self.assertEqual(await client.wait_for("client_identity"), {"display_name": "PC-Old"})

        await client.emit("update_status", "Ready")
        self.assertEqual(await controller.wait_for("update_status"), {"client": "PC-Old", "status": "Ready"})
        match = {"game_ip": "1.2.3.4", "game_port": 30000, "management_ip": "1.2.3.4", "management_port": 30123}
        await client.emit("join", match)
        joined = await controller.wait_for("update_status", lambda data: data.get("match"))
        self.assertEqual((joined["status"], joined["match"]), (30123, match))

        await controller.emit("client_event", {"event": "sail", "clients": ["PC-Old"], "sail_delay_seconds": 2})
        self.assertEqual(await client.wait_for("sail"), {"clients": ["PC-Old"], "sail_delay_seconds": 2})
        await controller.emit("region", "EU West - Amsterdam")
        await client.wait_for("region", lambda data: data == "EU West - Amsterdam")
        await controller.emit("set_anti_afk", {"client": "PC-Old", "enabled": True})
        self.assertEqual(await client.wait_for("anti_afk"), {"enabled": True})
        await client.emit("afk_state", {"enabled": True})
        self.assertEqual(await controller.wait_for("afk_state"), {"client": "PC-Old", "enabled": True})
        await controller.emit("kill_client", {"clients": ["PC-Old"]})
        await client.wait_for("shutdown_client")

        # A client without a gamertag is never part of the hold pool.
        self.assertEqual(self.server.holds.clients, {})

    async def test_legacy_string_auth(self) -> None:
        controller = await self.peer("Controller")
        await self.peer("PC-Legacy")
        self.assertEqual(await controller.wait_for("client_connect", lambda data: data), ["PC-Legacy"])

    async def test_a_wrong_key_is_still_refused_before_keys_are_required(self) -> None:
        await self.stop_server()
        self.config_overrides = {"require_client_key": False}
        await self.start_server()
        await self.peer({"name": "PC-Old", "type": "client"})
        peer = Peer()
        self.peers.append(peer)
        with self.assertRaises(socketio.exceptions.ConnectionError):
            await peer.connect(self.url, {"name": "PC-New", "type": "client", "key": "typo"})


class ShieldingTests(ServerTestCase):
    async def test_fleet_commands_and_reports_skip_a_held_client(self) -> None:
        controller = await self.controller()
        held = await self.hold_pc("Held", "PC-H")
        free = await self.hold_pc("Free", "PC-F", holds=False, mac="aa:bb:cc:dd:ee:02")
        bot = await self.bot()
        await self.reach_holding(bot, held, gamertag="Held")
        held.events.clear()
        free.events.clear()
        controller.events.clear()

        await controller.emit("client_event", {"event": "reset", "clients": ["PC-H", "PC-F"]})
        await controller.emit("client_event", {"event": "sail", "clients": ["PC-H", "PC-F"]})
        await controller.emit("client_event", {"event": "kill_game", "clients": ["PC-H", "PC-F"]})
        await controller.emit("region", "EU West - Amsterdam")
        await controller.emit("portspiking", True)
        await controller.emit("change_ship", {"client": "PC-H", "ship_type": "Sloop"})
        await controller.emit("invite_request", {"clients": "PC-H", "person_to_invite": "x"})
        await controller.emit("set_anti_afk", {"client": "PC-H", "enabled": True})
        await free.wait_for("invite_request")
        await free.wait_for("kill_game")
        await self.settle()
        self.assertEqual([name for name, _ in free.events], ["reset", "sail", "kill_game", "region", "portspiking", "client_ship", "invite_request"])
        self.assertEqual(held.events, [])

        match = {"game_ip": "1.2.3.4", "game_port": 30000, "management_ip": "1.2.3.4", "management_port": 30123}
        await held.emit("join", match)
        await held.emit("update_status", {"status": 30123, "match": match})
        await held.emit("update_status", "Ready")
        await held.emit("region", "US West - Seattle")
        await held.emit("portspiking", True)
        await free.emit("update_status", "Ready")
        await controller.wait_for("update_status", lambda data: data["client"] == "PC-F")
        await self.settle()
        self.assertEqual([data for data in controller.received("update_status") if data["client"] == "PC-H"], [])
        self.assertEqual([name for name, _ in free.events if name in ("region", "portspiking")], ["region", "portspiking"])
        self.assertEqual((await bot.call("hold_sync"))["holds"][0]["state"], "holding")

    async def test_stop_hold_from_the_controller(self) -> None:
        controller = await self.controller()
        pc = await self.hold_pc()
        bot = await self.bot()
        await self.reach_holding(bot, pc)
        await controller.emit("stop_hold", {"client": "PC-1"})
        done = await bot.wait_for("hold_update", lambda data: data["state"] == "done")
        self.assertEqual(done["reason"], "released_by_operator")
        self.assertEqual((await pc.wait_for("hold_end"))["reason"], "released_by_operator")

    async def test_stop_hold_before_holding_is_a_cancel(self) -> None:
        controller = await self.controller()
        pc = await self.hold_pc()
        bot = await self.bot()
        await bot.call("hold_request", {"request_id": "r1", "for": "x"})
        await pc.wait_for("hold_start")
        await controller.emit("stop_hold", {"hold_id": "bot:r1"})
        failed = await bot.wait_for("hold_update", lambda data: data["state"] == "failed")
        self.assertEqual(failed["reason"], "cancelled_by_operator")

    async def test_switching_anti_afk_off_ends_the_hold(self) -> None:
        controller = await self.controller()
        pc = await self.hold_pc()
        bot = await self.bot()
        await self.reach_holding(bot, pc)
        await controller.emit("set_anti_afk", {"client": "PC-1", "enabled": False})
        done = await bot.wait_for("hold_update", lambda data: data["state"] == "done")
        self.assertEqual(done["reason"], "released_by_operator")
        self.assertEqual(pc.received("anti_afk"), [])

    async def test_kill_ends_the_hold_then_stops_the_client(self) -> None:
        controller = await self.controller()
        pc = await self.hold_pc()
        bot = await self.bot()
        await self.reach_holding(bot, pc)
        await controller.emit("kill_client", {"clients": ["PC-1"]})
        await pc.wait_for("shutdown_client")
        self.assertEqual([name for name, _ in pc.events if name in ("hold_end", "shutdown_client")], ["hold_end", "shutdown_client"])
        await bot.wait_for("hold_update", lambda data: data["state"] == "done")

    async def test_a_wake_on_lan_problem_reaches_the_controller_and_is_remembered(self) -> None:
        controller = await self.controller()
        pc = await self.hold_pc(wol_problem="Fast Startup is still on")
        await controller.wait_for("hold_state", lambda data: data["pool"] and data["pool"][0]["wake_problem"] == "Fast Startup is still on")
        with open(self.registry_path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["clients"][0]["wake_problem"], "Fast Startup is still on")
        # The next connection without a problem clears it.
        await pc.close()
        await controller.wait_for("hold_state", lambda data: data["pool"] and not data["pool"][0]["online"])
        await self.hold_pc()
        await controller.wait_for("hold_state", lambda data: data["pool"] and data["pool"][0]["online"] and not data["pool"][0]["wake_problem"])

    async def test_an_unattended_setup_problem_is_remembered_while_the_pc_is_off(self) -> None:
        controller = await self.controller()
        problem = "Windows does not sign in by itself, so the client cannot start after a wake"
        pc = await self.hold_pc(setup_problem=problem)
        await controller.wait_for("hold_state", lambda data: data["pool"] and data["pool"][0]["setup_problem"] == problem)
        await pc.close()
        await controller.wait_for("hold_state", lambda data: data["pool"] and not data["pool"][0]["online"] and data["pool"][0]["setup_problem"] == problem)
        with open(self.registry_path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["clients"][0]["setup_problem"], problem)
        # Fixed on the PC: the next connection clears it.
        await self.hold_pc()
        await controller.wait_for("hold_state", lambda data: data["pool"] and data["pool"][0]["online"] and not data["pool"][0]["setup_problem"])

    async def test_the_reason_for_a_display_problem_reaches_the_controller(self) -> None:
        controller = await self.controller()
        pc = await self.hold_pc(display_ok=False, display_problem="no active display")
        await controller.wait_for("hold_state", lambda data: data["pool"] and data["pool"][0]["display_problem"] == "no active display")
        await pc.emit("display_health", {"ok": True})
        await controller.wait_for("hold_state", lambda data: data["pool"] and data["pool"][0]["healthy"] and not data["pool"][0]["display_problem"])
        await pc.emit("display_health", {"ok": False, "message": "the Windows session is locked"})
        await controller.wait_for("hold_state", lambda data: data["pool"] and data["pool"][0]["display_problem"] == "the Windows session is locked")

    async def test_holds_switch_and_attention_flag(self) -> None:
        controller = await self.controller()
        pc = await self.hold_pc()
        bot = await self.bot()
        await controller.emit("set_holds_enabled", {"client": "PC-1", "enabled": False})
        await controller.wait_for("hold_state", lambda data: data["pool"] and not data["pool"][0]["holds_enabled"])
        self.assertEqual((await bot.call("hold_request", {"request_id": "r1", "for": "x"}))["reason"], "no_free_client")
        controller.events.clear()
        await controller.emit("set_holds_enabled", {"key": "holdone", "enabled": True})
        await controller.wait_for("hold_state", lambda data: data["pool"] and data["pool"][0]["holds_enabled"])

        self.assertTrue((await bot.call("hold_request", {"request_id": "r2", "for": "x"}))["accepted"])
        await pc.wait_for("hold_start")
        await pc.emit("hold_progress", {"hold_id": "bot:r2", "phase": "failed", "message": "no game window"})
        await bot.wait_for("hold_update", lambda data: data["state"] == "failed")
        await pc.emit("hold_progress", {"hold_id": "bot:r2", "phase": "released"})
        await controller.wait_for("hold_state", lambda data: data["pool"] and data["pool"][0]["needs_attention"] == "no game window" and not data["pool"][0]["busy_hold"])
        self.assertEqual((await bot.call("hold_request", {"request_id": "r3", "for": "x"}))["reason"], "no_free_client")
        controller.events.clear()
        await controller.emit("clear_attention", {"client": "PC-1"})
        await controller.wait_for("hold_state", lambda data: data["pool"] and not data["pool"][0]["needs_attention"])
        self.assertTrue((await bot.call("hold_request", {"request_id": "r4", "for": "x"}))["accepted"])

    async def test_display_problem_takes_a_pc_out_of_the_pool(self) -> None:
        pc = await self.hold_pc()
        bot = await self.bot()
        await pc.emit("display_health", {"ok": False, "message": "screen capture is black"})
        await self.settle()
        self.assertEqual((await bot.call("hold_request", {"request_id": "r1", "for": "x"}))["reason"], "no_free_client")
        await pc.emit("display_health", {"ok": True})
        await self.settle()
        self.assertTrue((await bot.call("hold_request", {"request_id": "r2", "for": "x"}))["accepted"])

    async def test_pc_running_manual_anti_afk_is_left_alone(self) -> None:
        pc = await self.hold_pc()
        bot = await self.bot()
        await pc.emit("afk_state", {"enabled": True})
        await self.settle()
        self.assertEqual((await bot.call("hold_request", {"request_id": "r1", "for": "x"}))["reason"], "no_free_client")


class WakeAndRestartTests(ServerTestCase):
    async def test_sleeping_pc_is_woken_for_a_request(self) -> None:
        controller = await self.controller()
        pc = await self.hold_pc()
        await pc.close()
        await controller.wait_for("hold_state", lambda data: data["pool"] and not data["pool"][0]["online"])

        bot = await self.bot()
        ack = await bot.call("hold_request", {"request_id": "r1", "for": "x"})
        self.assertTrue(ack["accepted"], ack)
        await self.settle()
        self.assertEqual(
            [(mac, options["broadcast"]) for mac, options in self.wake_calls],
            [("aa:bb:cc:dd:ee:01", "192.168.1.255"), ("aa:bb:cc:dd:ee:01", "255.255.255.255")],
        )

        woken = await self.hold_pc()
        start = await woken.wait_for("hold_start")
        self.assertEqual(start["hold_id"], "bot:r1")

    async def test_wake_also_goes_out_through_the_configured_interface(self) -> None:
        await self.stop_server()
        self.config_overrides = {"wol_interfaces": ("hold-wol",), "wol_broadcasts": ("10.0.20.255",)}
        await self.start_server()
        controller = await self.controller()
        pc = await self.hold_pc()
        await pc.close()
        await self.settle()
        await controller.emit("wake_client", {"key": "holdone"})
        await self.settle()
        self.assertEqual(
            [(options["broadcast"], options.get("interface", "")) for _mac, options in self.wake_calls],
            [("192.168.1.255", ""), ("10.0.20.255", ""), ("255.255.255.255", ""), ("255.255.255.255", "hold-wol")],
        )

    async def test_registry_survives_a_server_restart_and_can_still_wake(self) -> None:
        pc = await self.hold_pc()
        await pc.close()
        await self.settle()
        await self.stop_server()
        await self.start_server()
        self.assertEqual(list(self.server.holds.clients), ["holdone"])
        bot = await self.bot()
        self.assertTrue((await bot.call("hold_request", {"request_id": "r1", "for": "x"}))["accepted"])
        await self.settle()
        self.assertEqual(len(self.wake_calls), 2)

    async def test_manual_wake_from_the_controller(self) -> None:
        controller = await self.controller()
        pc = await self.hold_pc()
        await pc.close()
        await self.settle()
        await controller.emit("wake_client", {"key": "holdone"})
        await self.settle()
        self.assertEqual(len(self.wake_calls), 2)

    async def test_running_hold_is_picked_up_again_after_a_server_restart(self) -> None:
        pc = await self.hold_pc()
        bot = await self.bot()
        await self.reach_holding(bot, pc)
        await self.stop_server()
        for peer in (pc, bot):
            await peer.close()
        await self.start_server()

        returned_bot = await self.bot()
        self.assertEqual((await returned_bot.call("hold_sync"))["holds"], [])
        status = {"hold_id": "bot:r1", "phase": "holding", "owner": "bot", "request_id": "r1", "for": {"player": "Dana"}}
        returned_pc = await self.hold_pc(hold=status)
        restored = await returned_bot.wait_for("hold_update")
        self.assertEqual((restored["request_id"], restored["state"], restored["gamertag"]), ("r1", "holding", "HoldOne"))
        await returned_bot.call("hold_release", {"request_id": "r1"})
        self.assertEqual((await returned_pc.wait_for("hold_end"))["hold_id"], "bot:r1")

    async def test_health_check(self) -> None:
        def fetch(path: str):
            try:
                with urllib.request.urlopen(self.url + path, timeout=5) as response:
                    return response.status, response.read()
            except urllib.error.HTTPError as error:
                return error.code, error.read()

        status, body = await asyncio.to_thread(fetch, "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"status": "ok", "clients": 0, "active_holds": 0})
        status, _ = await asyncio.to_thread(fetch, "/anything-else")
        self.assertEqual(status, 404)



def server_match(port: int) -> dict:
    return {"game_ip": "1.2.3.4", "game_port": 30000, "management_ip": "1.2.3.4", "management_port": port, "region": "EU West - Amsterdam"}


class FleetAutomationTests(ServerTestCase):
    """The spiking automation runs in the server; a controller only changes its settings."""

    async def free_pc(self, name: str) -> Peer:
        return await self.peer({"name": name, "type": "client", "key": CLIENT_KEY})

    async def setting(self, controller: Peer, name: str, value: Any) -> dict:
        return await controller.call("set_fleet_setting", {"name": name, "value": value})

    async def test_a_connecting_client_is_given_the_fleet_settings(self) -> None:
        controller = await self.controller()
        self.assertTrue((await self.setting(controller, "region", "EU West - Amsterdam"))["ok"])
        self.assertTrue((await self.setting(controller, "portspike", True))["ok"])
        await controller.close()
        pc = await self.free_pc("PC-A")
        self.assertEqual(await pc.wait_for("region"), "EU West - Amsterdam")
        self.assertIs(await pc.wait_for("portspiking"), True)

    async def test_settings_are_checked_and_shown_to_the_controller(self) -> None:
        controller = await self.controller()
        first = await controller.wait_for("fleet_state")
        self.assertEqual(first["automation"], {"mode": "off", "message": ""})
        self.assertFalse(first["settings"]["auto_spike"])

        refused = await self.setting(controller, "number_of_ships", "lots")
        self.assertFalse(refused["ok"])
        self.assertTrue(refused["message"])
        self.assertFalse((await self.setting(controller, "no_such_setting", 1))["ok"])
        self.assertTrue((await self.setting(controller, "number_of_ships", "2"))["ok"])
        self.assertTrue((await self.setting(controller, "auto_spike", True))["ok"])
        state = await controller.wait_for("fleet_state", lambda data: data["settings"]["auto_spike"])
        self.assertEqual(state["settings"]["number_of_ships"], 2)
        self.assertEqual(state["automation"]["mode"], "auto_spike")

        # Only the controller may change them.
        pc = await self.free_pc("PC-A")
        self.assertFalse((await pc.call("set_fleet_setting", {"name": "auto_spike", "value": False}))["ok"])
        await pc.emit("region", "US West - Seattle")
        await pc.emit("set_client_active", {"client": "PC-A", "active": False})
        await self.settle()
        self.assertTrue(self.server.fleet.settings.auto_spike)
        self.assertNotEqual(self.server.fleet.settings.region, "US West - Seattle")
        self.assertTrue(self.server.fleet.clients["PC-A"].active)

    async def test_auto_spike_runs_with_no_controller_connected(self) -> None:
        controller = await self.controller()
        await self.setting(controller, "number_of_ships", 2)
        await self.setting(controller, "auto_spike", True)
        await controller.close()
        await self.settle()
        self.assertIsNone(self.server.controller)

        first = await self.free_pc("PC-A")
        second = await self.free_pc("PC-B")
        await first.emit("update_status", "Ready")
        await self.settle()
        self.assertEqual(first.received("sail"), [])  # not before the whole fleet is ready
        await second.emit("update_status", "Ready")
        for pc, name in ((first, "PC-A"), (second, "PC-B")):
            sail = await pc.wait_for("sail")
            self.assertEqual(sail["clients"], [name])
            self.assertIsInstance(sail["sail_delay_seconds"], (int, float))

        # Two different servers: everybody is reset and tries again.
        await first.emit("join", server_match(30111))
        await second.emit("join", server_match(30222))
        self.assertEqual(await first.wait_for("reset"), ["PC-A"])
        self.assertEqual(await second.wait_for("reset"), ["PC-B"])
        first.events.clear()
        second.events.clear()
        await first.emit("update_status", "Ready")
        await second.emit("update_status", "Ready")
        await first.wait_for("sail")
        await second.wait_for("sail")

        # The same server: the automation stops and leaves the ships where they are.
        await first.emit("join", server_match(30333))
        await second.emit("join", server_match(30333))
        await self.settle()
        self.assertEqual(first.received("reset") + second.received("reset"), [])
        self.assertFalse(self.server.fleet.settings.auto_spike)

        returned = await self.controller()
        state = await returned.wait_for("fleet_state")
        self.assertFalse(state["settings"]["auto_spike"])
        self.assertIn("Match of 2 found", state["automation"]["message"])
        self.assertEqual(state["biggest_match"]["size"], 2)

    async def test_desired_port_mode_resets_until_the_port_comes_up(self) -> None:
        controller = await self.controller()
        pc = await self.free_pc("PC-A")
        await self.setting(controller, "desired_port", "042")
        await self.setting(controller, "desired_port_mode", True)
        await pc.emit("update_status", "Ready")
        await pc.wait_for("sail")
        await pc.emit("join", server_match(30111))
        self.assertEqual(await pc.wait_for("reset"), ["PC-A"])
        pc.events.clear()
        await pc.emit("update_status", "Ready")
        await pc.wait_for("sail")
        await pc.emit("join", server_match(30042))
        state = await controller.wait_for("fleet_state", lambda data: "found" in data["automation"]["message"])
        self.assertFalse(state["settings"]["desired_port_mode"])
        self.assertEqual(pc.received("reset"), [])

    async def test_an_unticked_or_held_client_is_not_part_of_the_automation(self) -> None:
        controller = await self.controller()
        held = await self.hold_pc("Held", "PC-H")
        skipped = await self.free_pc("PC-S")
        free = await self.free_pc("PC-F")
        bot = await self.bot()
        await self.reach_holding(bot, held, gamertag="Held")
        await controller.emit("set_client_active", {"client": "PC-S", "active": False})
        state = await controller.wait_for("fleet_state", lambda data: {"name": "PC-S", "active": False, "held": False} in data["clients"])
        self.assertIn({"name": "PC-H", "active": True, "held": True}, state["clients"])
        for pc in (held, skipped, free):
            pc.events.clear()

        await self.setting(controller, "number_of_ships", 1)
        await self.setting(controller, "auto_spike", True)
        await free.emit("update_status", "Ready")
        await free.wait_for("sail")
        await free.emit("join", server_match(30111))
        await controller.wait_for("fleet_state", lambda data: "Match of 1 found" in data["automation"]["message"])
        # A fleet action with no client list goes to the same selection.
        await controller.emit("client_event", {"event": "reset"})
        await free.wait_for("reset")
        await self.settle()
        self.assertEqual([name for name, _ in skipped.events if name in ("sail", "reset")], [])
        self.assertEqual([name for name, _ in held.events if name in ("sail", "reset", "region", "portspiking")], [])

    async def test_a_client_released_from_a_hold_gets_the_settings_it_missed(self) -> None:
        controller = await self.controller()
        pc = await self.hold_pc()
        bot = await self.bot()
        await self.reach_holding(bot, pc)
        await self.setting(controller, "region", "EU West - Amsterdam")
        await self.settle()
        self.assertEqual([data for data in pc.received("region") if data == "EU West - Amsterdam"], [])
        await bot.call("hold_release", {"request_id": "r1"})
        hold_id = (await pc.wait_for("hold_end"))["hold_id"]
        await pc.emit("hold_progress", {"hold_id": hold_id, "phase": "released"})
        self.assertEqual(await pc.wait_for("region", lambda data: data == "EU West - Amsterdam"), "EU West - Amsterdam")

    async def test_sail_from_the_controller_is_staggered_by_ship_size(self) -> None:
        controller = await self.controller()
        sloop = await self.free_pc("PC-A")
        galleon = await self.free_pc("PC-B")
        await sloop.emit("ship_state", {"ship_type": "Sloop"})
        await galleon.emit("ship_state", {"ship_type": "Galleon"})
        await controller.wait_for("client_ship_state", lambda data: data["client"] == "PC-B")
        await controller.emit("client_event", {"event": "sail", "clients": ["PC-A", "PC-B"]})
        small = await sloop.wait_for("sail")
        big = await galleon.wait_for("sail")
        self.assertEqual((small["clients"], big["clients"]), (["PC-A"], ["PC-B"]))
        self.assertLess(big["sail_delay_seconds"], small["sail_delay_seconds"])

    async def test_settings_survive_a_server_restart_but_the_modes_do_not(self) -> None:
        controller = await self.controller()
        await self.free_pc("PC-A")
        await self.setting(controller, "region", "EU West - Amsterdam")
        await self.setting(controller, "portspike", True)
        await self.setting(controller, "number_of_ships", 3)
        await self.setting(controller, "auto_spike", True)
        await controller.emit("set_client_active", {"client": "PC-A", "active": False})
        await controller.wait_for("fleet_state", lambda data: {"name": "PC-A", "active": False, "held": False} in data["clients"])
        fleet_path = os.path.join(self.folder.name, "fleet.json")
        with open(fleet_path, encoding="UTF-8") as handle:
            saved = json.load(handle)
        self.assertEqual((saved["region"], saved["portspike"], saved["number_of_ships"], saved["inactive_clients"]), ("EU West - Amsterdam", True, 3, ["PC-A"]))
        self.assertNotIn("auto_spike", saved)

        for peer in self.peers:
            await peer.close()
        await self.stop_server()
        await self.start_server()
        settings = self.server.fleet.settings
        self.assertEqual((settings.region, settings.portspike, settings.number_of_ships, settings.auto_spike), ("EU West - Amsterdam", True, 3, False))
        pc = await self.free_pc("PC-A")
        self.assertEqual(await pc.wait_for("region"), "EU West - Amsterdam")
        self.assertFalse(self.server.fleet.clients["PC-A"].active)


if __name__ == "__main__":
    unittest.main()
