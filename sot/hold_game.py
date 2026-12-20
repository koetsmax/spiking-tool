"""The game-facing half of a hold: everything HoldRunner asks of the PC, done with the real game."""

from __future__ import annotations

import asyncio
import os
from typing import Callable, Optional

from spiking_tool.display_check import check_display
from spiking_tool.hold_runner import REASON_BOOT_FAILED, HoldStepFailed

from .AntiAfkManager import HAZELNUT_IMAGE, AntiAfkManager
from .AutomationManager import AutomationManager
from .ConnectionManager import ConnectionManager
from .invite_accept import InviteAcceptor
from .SessionLoadTracker import SessionLoadTracker

# Optional template of the Continue button on the game's error dialog, so that errors other
# than the "connection lost" one are recognised while joining. Used only if the file exists.
ERROR_CONTINUE_IMAGE = "img/error_continue.png"


class SotHoldGame:
    def __init__(
        self,
        *,
        gamertag: str,
        sio,
        automation: AutomationManager,
        connection: ConnectionManager,
        anti_afk: AntiAfkManager,
        session_load: SessionLoadTracker,
        acceptor: InviteAcceptor,
        remembered_portspike: Callable[[], bool],
        log: Callable[[str, str], None],
        before_display_check: Optional[Callable[[], None]] = None,
    ) -> None:
        self.gamertag = gamertag
        self._sio = sio
        self._automation = automation
        self._connection = connection
        self._anti_afk = anti_afk
        self._session_load = session_load
        self._acceptor = acceptor
        self._remembered_portspike = remembered_portspike
        self._log = log
        self._before_display_check = before_display_check
        self._joined = False

    def note_join(self) -> None:
        """The connection monitor saw the game connect to a ship's server."""
        self._joined = True

    async def check_display(self) -> tuple[bool, str]:
        if self._before_display_check is not None:
            # Bring the virtual display in order first (main display, size); the game is
            # still closed at this point, so the layout may change.
            try:
                await asyncio.to_thread(self._before_display_check)
            except Exception as error:  # pylint: disable=broad-except
                self._log(f"[Hold] Preparing the display failed: {error}", "WARNING")
        return await asyncio.to_thread(check_display)

    async def boot_to_menu(self, on_step: Callable[[str], None]) -> None:
        self._automation.stop = False
        try:
            await self._automation.boot_to_menu(self._sio, on_step)
        except RuntimeError as error:
            raise HoldStepFailed(REASON_BOOT_FAILED, str(error)) from None

    async def enter_hold_mode(self) -> None:
        # With port spike on, the connection manager drops the client's own traffic for a
        # minute on every join, which would throw it off the ship it is trying to hold.
        self._connection.portspike = False
        self._connection.clear_disconnect()
        self._connection.forget_last_match()
        self._session_load.cancel()
        self._session_load.forget_match()
        self._joined = False
        await self._acceptor.prepare()

    async def leave_hold_mode(self) -> None:
        self._acceptor.close()
        self._connection.clear_disconnect()
        self._connection.forget_last_match()
        self._session_load.cancel()
        self._session_load.forget_match()
        self._connection.portspike = self._remembered_portspike()
        self._joined = False

    async def try_accept_invite(self) -> None:
        await self._acceptor.attempt()

    def join_seen(self) -> bool:
        return self._joined

    async def join_error(self) -> Optional[str]:
        screen = self._automation.screen
        if screen.screen_visible(HAZELNUT_IMAGE):
            return "The game showed the connection lost error while joining"
        if os.path.isfile(ERROR_CONTINUE_IMAGE) and screen.screen_visible(ERROR_CONTINUE_IMAGE):
            return "The game showed an error screen while joining"
        return None

    async def wait_until_loaded(self, timeout: float) -> bool:
        self._acceptor.close()
        self._session_load.begin_load_wait()
        return await self._session_load.wait_until_loaded(timeout)

    async def start_anti_afk(self) -> None:
        await self._anti_afk.start()

    async def stop_anti_afk(self) -> None:
        await self._anti_afk.stop()

    async def leave_session(self) -> None:
        """
        Closing the game takes the account off the ship from any screen: in the world, on
        the connection-error screen anti-AFK spends most of its time on, or mid-load.
        The next hold starts a fresh game anyway.
        """
        # Let any screen wait that is still polling in a worker thread notice and stop.
        self._automation.stop = True
        try:
            await asyncio.sleep(0.6)
        finally:
            # Must be off again before closing: the wait for the game to exit honours it too.
            self._automation.stop = False
        if not await self._automation.close_game():
            self._log("[Hold] The game is still running after the hold ended", "ERROR")
