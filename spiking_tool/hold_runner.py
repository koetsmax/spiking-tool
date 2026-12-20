"""Client side of a hold: boot the game, join on invite, hold with anti-AFK, clean up.

The runner drives one hold at a time and reports each phase to the server as
``hold_progress``. Everything that touches the game sits behind :class:`HoldGame`, so this
module has no Windows imports and the whole flow can be tested with a fake game.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Protocol

logger = logging.getLogger(__name__)

PHASE_BOOTING = "booting"
PHASE_READY = "ready"
PHASE_JOINING = "joining"
PHASE_HOLDING = "holding"
PHASE_FAILED = "failed"
PHASE_RELEASED = "released"
PHASE_CLEANUP = "cleanup"

REASON_BOOT_FAILED = "boot_failed"
REASON_INVITE_TIMEOUT = "invite_timeout"
REASON_BEARD_ERROR = "beard_error"
REASON_JOIN_TIMEOUT = "join_timeout"
REASON_AFK_ERROR = "afk_error"

_DEFAULT_REASON = {
    PHASE_BOOTING: REASON_BOOT_FAILED,
    PHASE_READY: REASON_INVITE_TIMEOUT,
    PHASE_JOINING: REASON_JOIN_TIMEOUT,
    PHASE_HOLDING: REASON_AFK_ERROR,
}

# The client gives up a little before the server's boot timeout, so the server hears which
# step stalled instead of only seeing its own timer run out.
BOOT_TIMEOUT_MARGIN_SECONDS = 15.0
MIN_BOOT_TIMEOUT_SECONDS = 30.0
# The server enforces the invite window; the client only does so itself if the server stays silent.
LOCAL_DEADLINE_GRACE_SECONDS = 30.0
ACCEPT_INTERVAL_SECONDS = 15.0
POLL_SECONDS = 1.0
CLEANUP_TIMEOUT_SECONDS = 180.0

EmitCallback = Callable[[str, dict], Awaitable[bool]]
LogCallback = Callable[[str, str], None]


class HoldStepFailed(Exception):
    """A step of the hold failed; ``reason`` is one of the hold failure codes."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class HoldJob:
    hold_id: str
    owner: str
    request_id: str
    target: Any
    boot_timeout: float = 300.0
    invite_window: float = 300.0
    join_timeout: float = 300.0

    @classmethod
    def from_payload(cls, data: Any) -> Optional["HoldJob"]:
        if not isinstance(data, dict):
            return None
        hold_id, owner, request_id = data.get("hold_id"), data.get("owner"), data.get("request_id")
        if not all(isinstance(value, str) and value for value in (hold_id, owner, request_id)):
            return None

        def seconds(name: str, default: float) -> float:
            value = data.get(name)
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else default

        return cls(
            hold_id=hold_id,
            owner=owner,
            request_id=request_id,
            target=data.get("for"),
            boot_timeout=seconds("boot_timeout", 300.0),
            invite_window=seconds("invite_window", 300.0),
            join_timeout=seconds("join_timeout", 300.0),
        )


class HoldGame(Protocol):
    """What the runner needs from the PC and the game."""

    gamertag: str

    async def check_display(self) -> tuple[bool, str]:
        """Can the screen be captured right now? Returns (ok, what is wrong)."""

    async def boot_to_menu(self, on_step: Callable[[str], None]) -> None:
        """Get a freshly started game to the main menu. Raise HoldStepFailed if it cannot."""

    async def enter_hold_mode(self) -> None:
        """Switch spiking behaviour off and forget the last match, so the next join is seen."""

    async def leave_hold_mode(self) -> None:
        """Put the spiking settings back."""

    async def try_accept_invite(self) -> None:
        """One attempt to accept a pending invite. Harmless when there is none."""

    def join_seen(self) -> bool:
        """Has the game connected to a ship's server since enter_hold_mode?"""

    async def join_error(self) -> Optional[str]:
        """Text of an error screen blocking the join, or None."""

    async def wait_until_loaded(self, timeout: float) -> bool:
        """Wait for the load-in to finish. False on timeout."""

    async def start_anti_afk(self) -> None: ...

    async def stop_anti_afk(self) -> None: ...

    async def leave_session(self) -> None:
        """Get off the ship from whatever screen the game shows."""


class HoldRunner:
    def __init__(
        self,
        game: HoldGame,
        emit: EmitCallback,
        *,
        log: LogCallback | None = None,
        clock: Callable[[], float] = time.monotonic,
        poll_seconds: float = POLL_SECONDS,
        accept_interval: float = ACCEPT_INTERVAL_SECONDS,
        deadline_grace: float = LOCAL_DEADLINE_GRACE_SECONDS,
        boot_margin: float = BOOT_TIMEOUT_MARGIN_SECONDS,
        cleanup_timeout: float = CLEANUP_TIMEOUT_SECONDS,
    ) -> None:
        self._game = game
        self._emit = emit
        self._log = log
        self._clock = clock
        self._poll_seconds = poll_seconds
        self._accept_interval = accept_interval
        self._deadline_grace = deadline_grace
        self._boot_margin = boot_margin
        self._cleanup_timeout = cleanup_timeout

        self._job: Optional[HoldJob] = None
        self._phase = ""
        self._task: Optional[asyncio.Task] = None
        self._cleanup_task: Optional[asyncio.Task] = None
        # Progress reports sent so far, replayed after a reconnect in case some were lost.
        self._reports: list[dict] = []
        self._hold_mode = False
        self._stopping_afk = False
        self._afk_stopped: Optional[asyncio.Event] = None
        self._afk_stop_message = ""

    # ------------------------------------------------------------------ state

    @property
    def active(self) -> bool:
        """True from hold_start until the PC has cleaned up; spiking commands are ignored meanwhile."""
        return self._job is not None

    @property
    def phase(self) -> str:
        return self._phase

    @property
    def job(self) -> Optional[HoldJob]:
        return self._job

    def status(self) -> Optional[dict]:
        """What the client tells the server about its hold when it (re)connects."""
        job = self._job
        if job is None:
            return None
        return {
            "hold_id": job.hold_id,
            "phase": self._phase,
            "owner": job.owner,
            "request_id": job.request_id,
            "for": job.target,
        }

    def _write_log(self, message: str, level: str = "INFO") -> None:
        if self._log:
            self._log(f"[Hold] {message}", level)
        else:
            logger.log(getattr(logging, level, logging.INFO), message)

    # ------------------------------------------------------------- reporting

    async def _send(self, payload: dict) -> None:
        try:
            await self._emit("hold_progress", payload)
        except Exception:
            logger.debug("hold_progress emit failed", exc_info=True)

    async def _report(self, phase: str, message: str = "", **extra: Any) -> None:
        job = self._job
        if job is None:
            return
        self._phase = phase
        payload = {"hold_id": job.hold_id, "phase": phase, "message": message, **extra}
        if phase == PHASE_BOOTING:
            # Only the latest boot step matters after a reconnect.
            self._reports = [report for report in self._reports if report["phase"] != PHASE_BOOTING]
        self._reports.append(payload)
        self._write_log(f"{job.request_id}: {phase}{' - ' + message if message else ''}")
        await self._send(payload)

    async def on_connected(self) -> None:
        """Replay progress after a reconnect; the server ignores what it already has."""
        for payload in list(self._reports):
            await self._send(payload)

    # ---------------------------------------------------------------- events

    async def start(self, job: HoldJob) -> None:
        """The server assigned this PC a hold."""
        if self._cleanup_task is not None:
            # Still getting off the previous ship; finish that first.
            await asyncio.shield(self._cleanup_task)
        if self._job is not None:
            if self._job.hold_id == job.hold_id:
                return
            self._write_log(f"Refusing {job.request_id}: already running {self._job.request_id}", "WARNING")
            await self._send({"hold_id": job.hold_id, "phase": PHASE_FAILED, "message": "client is busy with another hold"})
            await self._send({"hold_id": job.hold_id, "phase": PHASE_RELEASED})
            return
        self._job = job
        self._phase = PHASE_BOOTING
        self._reports = []
        self._afk_stopped = asyncio.Event()
        self._afk_stop_message = ""
        self._task = asyncio.create_task(self._run(job))

    async def end(self, hold_id: str, reason: str = "") -> None:
        """The server says this hold is over (released, timed out, stopped or stale)."""
        job = self._job
        if job is None or job.hold_id != hold_id:
            # Nothing of ours to stop; tell the server so it does not keep waiting.
            await self._send({"hold_id": hold_id, "phase": PHASE_RELEASED})
            return
        if self._cleanup_task is not None:
            return
        self._write_log(f"{job.request_id}: ended by the server ({reason or 'no reason'})")
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Hold task failed while being stopped")
        await self._finish()

    async def on_anti_afk_state(self, enabled: bool, message: str = "") -> None:
        """Anti-AFK switched on or off. Off while holding, without the runner asking, is a failure."""
        if enabled or self._stopping_afk or self._phase != PHASE_HOLDING or self._afk_stopped is None:
            return
        self._afk_stop_message = message or "Anti-AFK stopped unexpectedly"
        self._afk_stopped.set()

    async def abort_for_shutdown(self) -> None:
        """The client program is being closed: stop quickly, without the slow way off the ship."""
        task = self._task
        if task is not None and not task.done():
            task.cancel()
        self._job = None
        self._phase = ""
        self._reports = []

    # ------------------------------------------------------------------ flow

    async def _run(self, job: HoldJob) -> None:
        try:
            await self._boot(job)
            await self._wait_for_invite(job)
            await self._join(job)
            await self._hold(job)
        except asyncio.CancelledError:
            raise
        except HoldStepFailed as failure:
            await self._fail(failure.reason, failure.message)
        except Exception as error:
            logger.exception("Hold %s crashed", job.hold_id)
            await self._fail(_DEFAULT_REASON.get(self._phase, REASON_BOOT_FAILED), f"client error: {error}")

    async def _boot(self, job: HoldJob) -> None:
        await self._report(PHASE_BOOTING, "Checking the display")
        ok, problem = await self._game.check_display()
        if not ok:
            raise HoldStepFailed(REASON_BOOT_FAILED, f"display check failed: {problem}")

        step = {"name": "starting"}
        pending: list[str] = []

        def on_step(name: str) -> None:
            step["name"] = name
            pending.append(name)

        boot_finished = asyncio.Event()

        async def report_steps() -> None:
            while True:
                while pending:
                    await self._report(PHASE_BOOTING, pending.pop(0))
                if boot_finished.is_set():
                    return
                await asyncio.sleep(self._poll_seconds / 2)

        reporter = asyncio.create_task(report_steps())
        timeout = max(MIN_BOOT_TIMEOUT_SECONDS, job.boot_timeout - self._boot_margin)
        try:
            try:
                await asyncio.wait_for(self._game.boot_to_menu(on_step), timeout)
            except asyncio.TimeoutError:
                raise HoldStepFailed(REASON_BOOT_FAILED, f"boot stalled at: {step['name']}") from None
            # Let the reporter send the steps named just before the boot finished, so they
            # reach the server ahead of "ready" instead of being dropped.
            boot_finished.set()
            await reporter
        finally:
            reporter.cancel()
        self._hold_mode = True
        await self._game.enter_hold_mode()

    async def _wait_for_invite(self, job: HoldJob) -> None:
        await self._report(PHASE_READY, "Waiting for the invite", gamertag=self._game.gamertag)
        deadline = self._clock() + job.invite_window + self._deadline_grace
        next_attempt = self._clock()
        while not self._game.join_seen():
            now = self._clock()
            if now >= deadline:
                raise HoldStepFailed(REASON_INVITE_TIMEOUT, "No invite arrived in time")
            if now >= next_attempt:
                next_attempt = now + self._accept_interval
                try:
                    await self._game.try_accept_invite()
                except Exception:
                    logger.exception("Invite accept attempt failed")
            await asyncio.sleep(self._poll_seconds)

    async def _join(self, job: HoldJob) -> None:
        await self._report(PHASE_JOINING, "Invite accepted, loading onto the ship")
        loading = asyncio.create_task(self._game.wait_until_loaded(job.join_timeout + self._deadline_grace))
        try:
            while not loading.done():
                error = await self._game.join_error()
                if error:
                    raise HoldStepFailed(REASON_BEARD_ERROR, error)
                await asyncio.wait({loading}, timeout=self._poll_seconds)
            if not loading.result():
                raise HoldStepFailed(REASON_JOIN_TIMEOUT, "The game did not finish loading onto the ship")
        finally:
            if not loading.done():
                loading.cancel()
        error = await self._game.join_error()
        if error:
            raise HoldStepFailed(REASON_BEARD_ERROR, error)

    async def _hold(self, job: HoldJob) -> None:
        del job
        assert self._afk_stopped is not None
        self._afk_stopped.clear()
        # Set the phase first: an anti-AFK stop from here on is a failure of the hold.
        self._phase = PHASE_HOLDING
        await self._game.start_anti_afk()
        await self._report(PHASE_HOLDING, "On the ship with anti-AFK active")
        await self._afk_stopped.wait()
        raise HoldStepFailed(REASON_AFK_ERROR, self._afk_stop_message)

    async def _fail(self, reason: str, message: str) -> None:
        job = self._job
        if job is None:
            return
        self._write_log(f"{job.request_id}: failed ({reason}) {message}", "ERROR")
        self._phase = PHASE_FAILED
        payload = {"hold_id": job.hold_id, "phase": PHASE_FAILED, "reason": reason, "message": message}
        self._reports.append(payload)
        await self._send(payload)
        await self._finish()

    async def _finish(self) -> None:
        """Get the PC back to a clean state, then tell the server it is free."""
        if self._cleanup_task is None:
            self._cleanup_task = asyncio.create_task(self._cleanup())
        await asyncio.shield(self._cleanup_task)

    async def _cleanup(self) -> None:
        job = self._job
        failed = self._phase == PHASE_FAILED
        if not failed:
            self._phase = PHASE_CLEANUP
        try:
            self._stopping_afk = True
            try:
                await asyncio.wait_for(self._game.stop_anti_afk(), 30.0)
            except Exception:
                logger.exception("Stopping anti-AFK after a hold failed")
            try:
                await asyncio.wait_for(self._game.leave_session(), self._cleanup_timeout)
            except Exception:
                logger.exception("Leaving the session after a hold failed")
                self._write_log("Could not leave the session cleanly", "ERROR")
            if self._hold_mode:
                try:
                    await self._game.leave_hold_mode()
                except Exception:
                    logger.exception("Restoring settings after a hold failed")
        finally:
            self._stopping_afk = False
            self._hold_mode = False
            self._job = None
            self._phase = ""
            self._reports = []
            self._task = None
            self._cleanup_task = None
            if job is not None:
                self._write_log(f"{job.request_id}: cleaned up, PC is free")
                await self._send({"hold_id": job.hold_id, "phase": PHASE_RELEASED})
