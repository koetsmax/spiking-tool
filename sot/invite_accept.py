"""Accepting an incoming game invite on a hold PC.

Which route works has to be found on a real PC first (see ``tools/manual/test_accept_invite.py``), so
the route is a setting, ``invite_accept`` in config.toml:

``manual``
    Do nothing. A person accepts the invite on the PC. This is the default.
``guide``
    Hold the Xbox button of a virtual controller for two seconds, which is how Windows
    lets a controller accept the invite pop-up. Needs the ViGEmBus driver (``vgamepad``).
``keys: <steps>``
    Replay a fixed sequence, steps separated by commas:
    a key or combination (``win+g``, ``enter``), ``wait <seconds>``,
    ``hold <key> <seconds>`` or ``click <x> <y>`` (screen coordinates).
    Example: ``keys: win+g, wait 2, tab, enter``.

Parsing is plain Python; the keyboard, mouse and controller modules load only when a step runs.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger(__name__)

METHOD_MANUAL = "manual"
METHOD_GUIDE = "guide"
METHOD_KEYS = "keys"
GUIDE_HOLD_SECONDS = 2.0
MAX_STEP_SECONDS = 60.0


@dataclass(frozen=True)
class Step:
    kind: str  # "press", "wait", "hold" or "click"
    key: str = ""
    seconds: float = 0.0
    x: int = 0
    y: int = 0


def _seconds(text: str) -> float:
    value = float(text)
    if not 0 <= value <= MAX_STEP_SECONDS:
        raise ValueError(f"{text} seconds is outside 0-{MAX_STEP_SECONDS:.0f}")
    return value


def parse_steps(text: str) -> list[Step]:
    """Parse the part after ``keys:``. Raises ``ValueError`` with the offending step."""
    steps: list[Step] = []
    for raw in text.split(","):
        part = raw.strip().lower()
        if not part:
            continue
        words = part.split()
        try:
            if words[0] == "wait" and len(words) == 2:
                steps.append(Step("wait", seconds=_seconds(words[1])))
            elif words[0] == "hold" and len(words) == 3:
                steps.append(Step("hold", key=words[1], seconds=_seconds(words[2])))
            elif words[0] == "click" and len(words) == 3:
                steps.append(Step("click", x=int(words[1]), y=int(words[2])))
            elif len(words) == 1 and words[0] not in ("wait", "hold", "click"):
                steps.append(Step("press", key=words[0]))
            else:
                raise ValueError("not a key, 'wait N', 'hold KEY N' or 'click X Y'")
        except ValueError as error:
            raise ValueError(f"bad invite_accept step {raw.strip()!r}: {error}") from None
    if not steps:
        raise ValueError("invite_accept 'keys:' needs at least one step")
    return steps


def parse_method(setting: Optional[str]) -> tuple[str, list[Step]]:
    """Turn the config value into (method, steps). Raises ``ValueError`` for an unknown value."""
    text = (setting or "").strip() or METHOD_MANUAL
    lowered = text.lower()
    if lowered in (METHOD_MANUAL, METHOD_GUIDE):
        return lowered, []
    if lowered.startswith(METHOD_KEYS + ":"):
        return METHOD_KEYS, parse_steps(text[len(METHOD_KEYS) + 1 :])
    raise ValueError(f"unknown invite_accept value {text!r} (use manual, guide or keys: ...)")


class InviteAcceptor:
    def __init__(self, setting: Optional[str] = None, *, log: Optional[Callable[[str, str], None]] = None) -> None:
        self._log = log
        try:
            self.method, self._steps = parse_method(setting)
        except ValueError as error:
            self._write(f"{error}; falling back to manual", "ERROR")
            self.method, self._steps = METHOD_MANUAL, []
        self._pad = None

    def _write(self, message: str, level: str = "INFO") -> None:
        if self._log:
            self._log(message, level)
        else:
            logger.log(getattr(logging, level, logging.INFO), message)

    async def prepare(self) -> None:
        """Called when a hold starts waiting for its invite."""
        if self.method == METHOD_MANUAL:
            self._write("invite_accept is 'manual': someone has to accept the invite on this PC", "WARNING")
        elif self.method == METHOD_GUIDE and self._pad is None:
            # Plug the virtual controller in early, so Windows shows the controller prompt.
            import vgamepad

            self._pad = vgamepad.VX360Gamepad()
            self._write("Virtual controller connected for accepting the invite")

    async def attempt(self) -> None:
        """One try at accepting a pending invite."""
        if self.method == METHOD_GUIDE:
            await self._hold_guide()
        elif self.method == METHOD_KEYS:
            await self._replay()

    async def _hold_guide(self) -> None:
        import vgamepad

        if self._pad is None:
            self._pad = vgamepad.VX360Gamepad()
        button = vgamepad.XUSB_BUTTON.XUSB_GAMEPAD_GUIDE
        self._pad.press_button(button=button)
        self._pad.update()
        try:
            await asyncio.sleep(GUIDE_HOLD_SECONDS)
        finally:
            self._pad.release_button(button=button)
            self._pad.update()

    async def _replay(self) -> None:
        import keyboard

        for step in self._steps:
            if step.kind == "wait":
                await asyncio.sleep(step.seconds)
            elif step.kind == "press":
                keyboard.press_and_release(step.key)
                await asyncio.sleep(0.3)
            elif step.kind == "hold":
                keyboard.press(step.key)
                try:
                    await asyncio.sleep(step.seconds)
                finally:
                    keyboard.release(step.key)
            elif step.kind == "click":
                import pyautogui

                pyautogui.click(step.x, step.y)
                await asyncio.sleep(0.3)

    def close(self) -> None:
        """Unplug the virtual controller, so it cannot steer the game during the hold."""
        self._pad = None
