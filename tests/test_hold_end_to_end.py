"""The real server and the real client-side hold runner talking over sockets; only the game is fake."""

from __future__ import annotations

import asyncio

import socketio

from spiking_tool.hold_runner import HoldJob, HoldRunner
from tests.test_hold_runner import FakeGame
from tests.test_server_sockets import CLIENT_KEY, ServerTestCase


class HoldPc:
    """A client wired the way client.py and client_handlers.py wire the real one."""

    def __init__(self, url: str, gamertag: str = "HoldOne", name: str = "PC-1") -> None:
        self.url = url
        self.game = FakeGame()
        self.game.gamertag = gamertag
        self.sio = socketio.AsyncClient(reconnection=False)
        self.runner = HoldRunner(self.game, self._emit, poll_seconds=0.02, accept_interval=0.1, cleanup_timeout=2)
        self._base_auth = {"name": name, "type": "client", "key": CLIENT_KEY, "gamertag": gamertag, "version": "3.6.0", "capabilities": ["hold"], "holds": True, "mac": "aa:bb:cc:dd:ee:01", "broadcast": "192.168.1.255"}

        @self.sio.event
        async def connect():
            asyncio.create_task(self._replay_when_connected())

        @self.sio.event
        async def hold_start(data):
            await self.runner.start(HoldJob.from_payload(data))

        @self.sio.event
        async def hold_end(data):
            await self.runner.end(data["hold_id"], data.get("reason", ""))

    async def _replay_when_connected(self) -> None:
        # Same as report_hold_state_after_connect in client_handlers.py: the socket only counts
        # as connected after the connect handler has returned.
        for _ in range(200):
            if self.sio.connected:
                break
            await asyncio.sleep(0.01)
        else:
            return
        await self.runner.on_connected()

    async def _emit(self, event: str, data: dict) -> bool:
        if not self.sio.connected:
            return False
        await self.sio.emit(event, data)
        return True

    def auth(self) -> dict:
        return {**self._base_auth, "display_ok": True, "afk": self.game.afk_on, "hold": self.runner.status()}

    async def connect(self, url: str | None = None) -> None:
        await self.sio.connect(url or self.url, auth=self.auth, wait_timeout=5)

    async def close(self) -> None:
        if self.sio.connected:
            await self.sio.disconnect()


class HoldEndToEndTests(ServerTestCase):
    async def hold_pc(self, *args, **kwargs) -> HoldPc:  # type: ignore[override]
        pc = HoldPc(self.url, *args, **kwargs)
        self.peers.append(pc)  # closed in tearDown
        await pc.connect()
        return pc

    async def until(self, condition, timeout: float = 5.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not condition():
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("condition not met in time")
            await asyncio.sleep(0.01)

    async def test_whole_hold(self) -> None:
        controller = await self.controller()
        pc = await self.hold_pc()
        bot = await self.bot()

        ack = await bot.call("hold_request", {"request_id": "r1", "for": {"player": "Dana"}})
        self.assertTrue(ack["accepted"], ack)
        ready = await bot.wait_for("hold_update", lambda data: data["state"] == "ready_for_invite")
        self.assertEqual(ready["gamertag"], "HoldOne")
        steps = [data["message"] for data in bot.received("hold_update") if data["state"] == "booting"]
        self.assertIn("Waiting for the start screen", steps)

        pc.game.joined = True  # the invite was accepted and the game connected to the ship
        await bot.wait_for("hold_update", lambda data: data["state"] == "holding")
        self.assertTrue(pc.game.afk_on)
        await controller.wait_for("hold_state", lambda data: data["holds"] and data["holds"][0]["state"] == "holding")

        release = await bot.call("hold_release", {"request_id": "r1"})
        self.assertEqual(release["state"], "done")
        await self.until(lambda: not pc.runner.active)
        self.assertFalse(pc.game.afk_on)
        self.assertEqual(pc.game.calls[-3:], ["afk_off", "leave", "leave_hold_mode"])
        await controller.wait_for("hold_state", lambda data: not data["holds"] and data["pool"] and not data["pool"][0]["busy_hold"])
        again = await bot.call("hold_request", {"request_id": "r2", "for": "next"})
        self.assertTrue(again["accepted"], again)

    async def test_boot_failure_on_one_pc_is_retried_on_another(self) -> None:
        first = await self.hold_pc("Alpha", "PC-A")
        second = await self.hold_pc("Bravo", "PC-B")
        first.game.display = (False, "no active display")
        bot = await self.bot()
        await bot.call("hold_request", {"request_id": "r1", "for": "x"})
        ready = await bot.wait_for("hold_update", lambda data: data["state"] == "ready_for_invite")
        self.assertEqual((ready["gamertag"], ready["attempt"]), ("Bravo", 2))
        await self.until(lambda: not first.runner.active)
        self.assertIn("no active display", self.server.holds.clients["alpha"].needs_attention)
        self.assertTrue(second.runner.active)

    async def test_game_error_while_joining_reaches_the_bot(self) -> None:
        pc = await self.hold_pc()
        pc.game.load_seconds = 30
        bot = await self.bot()
        await bot.call("hold_request", {"request_id": "r1", "for": "x"})
        await bot.wait_for("hold_update", lambda data: data["state"] == "ready_for_invite")
        pc.game.joined = True
        await bot.wait_for("hold_update", lambda data: data["state"] == "joining")
        pc.game.error = "The game showed an error screen while joining"
        failed = await bot.wait_for("hold_update", lambda data: data["state"] == "failed")
        self.assertEqual((failed["reason"], failed["message"]), ("beard_error", "The game showed an error screen while joining"))
        await self.until(lambda: not pc.runner.active)

    async def test_anti_afk_failure_ends_the_hold(self) -> None:
        pc = await self.hold_pc()
        bot = await self.bot()
        await bot.call("hold_request", {"request_id": "r1", "for": "x"})
        await bot.wait_for("hold_update", lambda data: data["state"] == "ready_for_invite")
        pc.game.joined = True
        await bot.wait_for("hold_update", lambda data: data["state"] == "holding")
        await pc.runner.on_anti_afk_state(False, "Sea of Thieves is not running")
        failed = await bot.wait_for("hold_update", lambda data: data["state"] == "failed")
        self.assertEqual((failed["reason"], failed["message"]), ("afk_error", "Sea of Thieves is not running"))

    async def test_progress_made_while_disconnected_arrives_on_reconnect(self) -> None:
        pc = await self.hold_pc()
        bot = await self.bot()
        await bot.call("hold_request", {"request_id": "r1", "for": "x"})
        await bot.wait_for("hold_update", lambda data: data["state"] == "ready_for_invite")
        await pc.close()
        pc.game.joined = True
        await self.until(lambda: pc.runner.phase == "holding")
        await pc.connect()
        await bot.wait_for("hold_update", lambda data: data["state"] == "holding")

    async def test_hold_carries_on_through_a_server_restart(self) -> None:
        pc = await self.hold_pc()
        bot = await self.bot()
        await bot.call("hold_request", {"request_id": "r1", "for": {"player": "Dana"}})
        await bot.wait_for("hold_update", lambda data: data["state"] == "ready_for_invite")
        pc.game.joined = True
        await bot.wait_for("hold_update", lambda data: data["state"] == "holding")

        await self.stop_server()
        await pc.close()
        await bot.close()
        await self.start_server()
        self.assertTrue(pc.game.afk_on)

        returned_bot = await self.bot()
        await pc.connect(self.url)
        restored = await returned_bot.wait_for("hold_update", lambda data: data["state"] == "holding")
        self.assertEqual((restored["request_id"], restored["gamertag"]), ("r1", "HoldOne"))
        await returned_bot.call("hold_release", {"request_id": "r1"})
        await self.until(lambda: not pc.runner.active)
        self.assertFalse(pc.game.afk_on)

    async def test_hold_ended_while_the_pc_was_away_is_cleaned_up_when_it_returns(self) -> None:
        pc = await self.hold_pc()
        bot = await self.bot()
        await bot.call("hold_request", {"request_id": "r1", "for": "x"})
        await bot.wait_for("hold_update", lambda data: data["state"] == "ready_for_invite")
        pc.game.joined = True
        await bot.wait_for("hold_update", lambda data: data["state"] == "holding")
        await pc.close()
        await bot.wait_for("hold_update", lambda data: data["state"] == "failed")  # reconnect grace ran out
        self.assertTrue(pc.runner.active)
        await pc.connect()
        await self.until(lambda: not pc.runner.active)
        self.assertFalse(pc.game.afk_on)
        self.assertIn("leave", pc.game.calls)
