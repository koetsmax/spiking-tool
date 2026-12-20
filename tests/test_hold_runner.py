"""The client-side hold flow, driven with a fake game (no Windows, no real waiting)."""

from __future__ import annotations

import asyncio
import unittest
import unittest.mock
from typing import Callable, Optional

from spiking_tool.hold_runner import HoldJob, HoldRunner, HoldStepFailed


class FakeGame:
    gamertag = "HoldOne"

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.display = (True, "")
        self.boot_seconds = 0.0
        self.boot_error: Optional[HoldStepFailed] = None
        self.joined = False
        self.error: Optional[str] = None
        self.load_result = True
        self.load_seconds = 0.0
        self.afk_on = False
        self.leave_error: Optional[Exception] = None
        self.leave_seconds = 0.0

    async def check_display(self):
        self.calls.append("check_display")
        return self.display

    async def boot_to_menu(self, on_step: Callable[[str], None]) -> None:
        self.calls.append("boot")
        on_step("Launching the game")
        if self.boot_error:
            raise self.boot_error
        on_step("Waiting for the start screen")
        await asyncio.sleep(self.boot_seconds)

    async def enter_hold_mode(self) -> None:
        self.calls.append("enter_hold_mode")

    async def leave_hold_mode(self) -> None:
        self.calls.append("leave_hold_mode")

    async def try_accept_invite(self) -> None:
        self.calls.append("accept")

    def join_seen(self) -> bool:
        return self.joined

    async def join_error(self):
        return self.error

    async def wait_until_loaded(self, timeout: float) -> bool:
        self.calls.append("wait_loaded")
        await asyncio.sleep(self.load_seconds)
        return self.load_result

    async def start_anti_afk(self) -> None:
        self.calls.append("afk_on")
        self.afk_on = True

    async def stop_anti_afk(self) -> None:
        self.calls.append("afk_off")
        self.afk_on = False

    async def leave_session(self) -> None:
        self.calls.append("leave")
        await asyncio.sleep(self.leave_seconds)
        if self.leave_error:
            raise self.leave_error


JOB = HoldJob(hold_id="bot:r1", owner="bot", request_id="r1", target={"player": "Dana"}, boot_timeout=300, invite_window=300, join_timeout=300)


class HoldRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.game = FakeGame()
        self.sent: list[dict] = []
        self.connected = True

        async def emit(event: str, data: dict) -> bool:
            self.assertEqual(event, "hold_progress")
            if self.connected:
                self.sent.append(data)
            return self.connected

        self.runner = HoldRunner(self.game, emit, poll_seconds=0.01, accept_interval=0.03, deadline_grace=0.0, boot_margin=0.0, cleanup_timeout=0.5)

    def phases(self) -> list[str]:
        return [report["phase"] for report in self.sent]

    async def until(self, condition: Callable[[], bool], timeout: float = 2.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not condition():
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"condition not met; sent={self.sent} calls={self.game.calls}")
            await asyncio.sleep(0.005)

    async def to_holding(self) -> None:
        await self.runner.start(JOB)
        await self.until(lambda: "ready" in self.phases())
        self.game.joined = True
        await self.until(lambda: "holding" in self.phases())

    async def test_full_hold_then_release(self) -> None:
        await self.runner.start(JOB)
        await self.until(lambda: "ready" in self.phases())
        ready = next(report for report in self.sent if report["phase"] == "ready")
        self.assertEqual((ready["hold_id"], ready["gamertag"]), ("bot:r1", "HoldOne"))
        # A boot that finishes at once must not swallow the steps it named on the way.
        boot_steps = [report["message"] for report in self.sent[: self.sent.index(ready)] if report["phase"] == "booting"]
        self.assertEqual(boot_steps, ["Checking the display", "Launching the game", "Waiting for the start screen"])
        self.assertEqual(self.runner.status(), {"hold_id": "bot:r1", "phase": "ready", "owner": "bot", "request_id": "r1", "for": {"player": "Dana"}})
        await self.until(lambda: self.game.calls.count("accept") >= 2)

        self.game.joined = True
        await self.until(lambda: "holding" in self.phases())
        self.assertTrue(self.game.afk_on)
        self.assertTrue(self.runner.active)
        self.assertLess(self.game.calls.index("enter_hold_mode"), self.game.calls.index("accept"))
        accepts_before = self.game.calls.count("accept")
        await asyncio.sleep(0.1)
        self.assertEqual(self.game.calls.count("accept"), accepts_before)

        await self.runner.end("bot:r1", "released")
        self.assertEqual(self.phases()[-1], "released")
        self.assertNotIn("failed", self.phases())
        self.assertEqual(self.game.calls[-3:], ["afk_off", "leave", "leave_hold_mode"])
        self.assertFalse(self.runner.active)
        self.assertIsNone(self.runner.status())
        order = [phase for index, phase in enumerate(self.phases()) if index == 0 or self.phases()[index - 1] != phase]
        self.assertEqual(order, ["booting", "ready", "joining", "holding", "released"])

    async def test_display_problem_fails_before_touching_the_game(self) -> None:
        self.game.display = (False, "screen capture is black")
        await self.runner.start(JOB)
        await self.until(lambda: "released" in self.phases())
        failed = next(report for report in self.sent if report["phase"] == "failed")
        self.assertEqual(failed["reason"], "boot_failed")
        self.assertIn("screen capture is black", failed["message"])
        self.assertNotIn("boot", self.game.calls)
        self.assertNotIn("leave_hold_mode", self.game.calls)

    async def test_boot_that_hangs_is_cut_off_and_names_the_step(self) -> None:
        self.game.boot_seconds = 60
        job = HoldJob("bot:r1", "bot", "r1", "x", boot_timeout=0.05)
        with unittest.mock.patch("spiking_tool.hold_runner.MIN_BOOT_TIMEOUT_SECONDS", 0.05):
            await self.runner.start(job)
            await self.until(lambda: "released" in self.phases())
        failed = next(report for report in self.sent if report["phase"] == "failed")
        self.assertEqual(failed["reason"], "boot_failed")
        self.assertEqual(failed["message"], "boot stalled at: Waiting for the start screen")
        self.assertIn("leave", self.game.calls)

    async def test_boot_error_from_the_game(self) -> None:
        self.game.boot_error = HoldStepFailed("boot_failed", "could not start the game")
        await self.runner.start(JOB)
        await self.until(lambda: "released" in self.phases())
        failed = next(report for report in self.sent if report["phase"] == "failed")
        self.assertEqual((failed["reason"], failed["message"]), ("boot_failed", "could not start the game"))

    async def test_invite_window_runs_out_locally_if_the_server_is_silent(self) -> None:
        job = HoldJob("bot:r1", "bot", "r1", "x", invite_window=0.05)
        await self.runner.start(job)
        await self.until(lambda: "released" in self.phases())
        failed = next(report for report in self.sent if report["phase"] == "failed")
        self.assertEqual(failed["reason"], "invite_timeout")
        self.assertIn("leave_hold_mode", self.game.calls)

    async def test_error_screen_while_joining(self) -> None:
        self.game.load_seconds = 60
        await self.runner.start(JOB)
        await self.until(lambda: "ready" in self.phases())
        self.game.joined = True
        await self.until(lambda: "joining" in self.phases())
        self.game.error = "Lavenderbeard"
        await self.until(lambda: "released" in self.phases())
        failed = next(report for report in self.sent if report["phase"] == "failed")
        self.assertEqual((failed["reason"], failed["message"]), ("beard_error", "Lavenderbeard"))
        self.assertNotIn("afk_on", self.game.calls)

    async def test_load_in_timeout(self) -> None:
        self.game.load_result = False
        await self.runner.start(JOB)
        await self.until(lambda: "ready" in self.phases())
        self.game.joined = True
        await self.until(lambda: "released" in self.phases())
        failed = next(report for report in self.sent if report["phase"] == "failed")
        self.assertEqual(failed["reason"], "join_timeout")

    async def test_unexpected_anti_afk_stop_fails_the_hold(self) -> None:
        await self.to_holding()
        await self.runner.on_anti_afk_state(False, "Sea of Thieves is not running")
        await self.until(lambda: "released" in self.phases())
        failed = next(report for report in self.sent if report["phase"] == "failed")
        self.assertEqual((failed["reason"], failed["message"]), ("afk_error", "Sea of Thieves is not running"))

    async def test_anti_afk_stop_during_release_is_not_a_failure(self) -> None:
        await self.to_holding()
        original = self.game.stop_anti_afk

        async def stop_and_notify() -> None:
            await original()
            await self.runner.on_anti_afk_state(False)

        self.game.stop_anti_afk = stop_and_notify
        await self.runner.end("bot:r1", "released")
        self.assertNotIn("failed", self.phases())

    async def test_release_while_booting_cancels_the_boot(self) -> None:
        self.game.boot_seconds = 60
        await self.runner.start(JOB)
        await self.until(lambda: "boot" in self.game.calls)
        await self.runner.end("bot:r1", "released")
        self.assertEqual(self.phases()[-1], "released")
        self.assertNotIn("failed", self.phases())
        self.assertNotIn("enter_hold_mode", self.game.calls)
        self.assertIn("leave", self.game.calls)
        self.assertFalse(self.runner.active)

    async def test_end_for_an_unknown_hold_just_answers_released(self) -> None:
        await self.runner.end("bot:other", "stale")
        self.assertEqual(self.sent, [{"hold_id": "bot:other", "phase": "released"}])
        await self.to_holding()
        await self.runner.end("bot:other", "stale")
        self.assertTrue(self.runner.active)
        self.assertEqual(self.runner.phase, "holding")

    async def test_second_hold_is_refused_while_one_runs(self) -> None:
        await self.to_holding()
        other = HoldJob("bot:r2", "bot", "r2", "x")
        await self.runner.start(other)
        self.assertEqual([(report["hold_id"], report["phase"]) for report in self.sent[-2:]], [("bot:r2", "failed"), ("bot:r2", "released")])
        self.assertEqual(self.runner.job.hold_id, "bot:r1")
        await self.runner.start(JOB)  # a repeated hold_start for the running hold changes nothing
        self.assertEqual(self.runner.phase, "holding")

    async def test_new_hold_waits_for_the_previous_cleanup(self) -> None:
        await self.to_holding()
        self.game.leave_seconds = 0.1
        ending = asyncio.create_task(self.runner.end("bot:r1", "released"))
        await self.until(lambda: "leave" in self.game.calls)
        self.game.joined = False
        await self.runner.start(HoldJob("bot:r2", "bot", "r2", "x"))
        await ending
        self.assertEqual(self.runner.job.hold_id, "bot:r2")
        await self.until(lambda: any(report["hold_id"] == "bot:r2" for report in self.sent))
        released_at = next(index for index, report in enumerate(self.sent) if report == {"hold_id": "bot:r1", "phase": "released"})
        first_r2 = next(index for index, report in enumerate(self.sent) if report["hold_id"] == "bot:r2")
        self.assertLess(released_at, first_r2)

    async def test_cleanup_survives_a_leave_that_fails_or_hangs(self) -> None:
        await self.to_holding()
        self.game.leave_error = RuntimeError("window gone")
        await self.runner.end("bot:r1", "released")
        self.assertEqual(self.phases()[-1], "released")
        self.assertIn("leave_hold_mode", self.game.calls)

        self.game.leave_error = None
        self.game.leave_seconds = 60
        self.game.joined = False
        await self.runner.start(JOB)
        await self.until(lambda: self.runner.phase == "ready")
        await self.runner.end("bot:r1", "released")
        self.assertFalse(self.runner.active)

    async def test_progress_is_replayed_after_a_reconnect(self) -> None:
        await self.runner.start(JOB)
        await self.until(lambda: "ready" in self.phases())
        self.connected = False
        self.game.joined = True
        await self.until(lambda: self.runner.phase == "holding")
        self.assertNotIn("holding", self.phases())
        self.assertEqual(self.runner.status()["phase"], "holding")

        self.connected = True
        self.sent.clear()
        await self.runner.on_connected()
        self.assertEqual(self.phases(), ["booting", "ready", "joining", "holding"])

    async def test_failure_while_offline_is_delivered_after_reconnect(self) -> None:
        await self.to_holding()
        self.connected = False
        self.game.leave_seconds = 0.2
        await self.runner.on_anti_afk_state(False, "game crashed")
        await self.until(lambda: self.runner.phase == "failed")
        self.assertEqual(self.runner.status()["phase"], "failed")
        self.connected = True
        self.sent.clear()
        await self.runner.on_connected()
        self.assertEqual(self.sent[-1]["phase"], "failed")
        self.assertEqual(self.sent[-1]["reason"], "afk_error")
        await self.until(lambda: not self.runner.active)
        self.assertEqual(self.sent[-1], {"hold_id": "bot:r1", "phase": "released"})

    async def test_job_payload_parsing(self) -> None:
        job = HoldJob.from_payload({"hold_id": "bot:r1", "owner": "bot", "request_id": "r1", "for": "x", "boot_timeout": 120, "invite_window": "soon", "join_timeout": -5})
        self.assertEqual((job.boot_timeout, job.invite_window, job.join_timeout), (120.0, 300.0, 300.0))
        self.assertIsNone(HoldJob.from_payload({"hold_id": "bot:r1"}))
        self.assertIsNone(HoldJob.from_payload("nonsense"))
        self.assertIsNone(HoldJob.from_payload({"hold_id": "", "owner": "bot", "request_id": "r1"}))


if __name__ == "__main__":
    import unittest.mock

    unittest.main()
