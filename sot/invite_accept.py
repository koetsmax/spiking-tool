"""Accepting an incoming game invite on a hold PC.

``invite_accept`` in config.toml picks how:

``auto``
    Look for the invite in the game window and press Enter when it is there. Nothing is
    pressed while it is not on screen. This is the default.
``manual``
    Do nothing. A person accepts the invite on the PC.

The template is built in (``sot/templates/accept_invite.png``): the words "has invited you
to join their crew in High Seas.", without the name of whoever invites. A file
``img/accept_invite.png`` in the client's folder takes its place, for when a game update
changes how the invite looks.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

METHOD_MANUAL = "manual"
METHOD_AUTO = "auto"
# Optional replacement next to the client, like the other templates in img/.
INVITE_IMAGE = "img/accept_invite.png"
BUILT_IN_INVITE_IMAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "accept_invite.png")


def parse_method(setting: Optional[str]) -> str:
    """Turn the config value into a method. Raises ``ValueError`` for an unknown value."""
    text = (setting or "").strip() or METHOD_AUTO
    lowered = text.lower()
    if lowered in (METHOD_MANUAL, METHOD_AUTO):
        return lowered
    raise ValueError(f"unknown invite_accept value {text!r} (use auto or manual)")


def invite_image_path() -> Optional[str]:
    """The template to look for: the one in img/ when there is one, else the built-in one."""
    for path in (INVITE_IMAGE, BUILT_IN_INVITE_IMAGE):
        if os.path.isfile(path):
            return path
    return None


def _press_enter() -> None:
    import keyboard

    keyboard.press_and_release("enter")


class InviteAcceptor:
    """
    ``screen`` is the client's ``GameScreenMatcher``; ``press_enter`` and ``find_image`` are
    replaceable for tests.
    """

    def __init__(
        self,
        setting: Optional[str] = None,
        *,
        log: Optional[Callable[[str, str], None]] = None,
        screen: Any = None,
        press_enter: Callable[[], None] = _press_enter,
        find_image: Callable[[], Optional[str]] = invite_image_path,
    ) -> None:
        self._log = log
        self._screen = screen
        self._press_enter = press_enter
        self._find_image = find_image
        self._image: Optional[str] = None
        try:
            self.method = parse_method(setting)
        except ValueError as error:
            self._write(f"{error}; falling back to manual", "ERROR")
            self.method = METHOD_MANUAL

    def _write(self, message: str, level: str = "INFO") -> None:
        if self._log:
            self._log(message, level)
        else:
            logger.log(getattr(logging, level, logging.INFO), message)

    async def prepare(self) -> None:
        """Called when a hold starts waiting for its invite."""
        self._image = None
        if self.method == METHOD_MANUAL:
            self._write("invite_accept is 'manual': someone has to accept the invite on this PC", "WARNING")
            return
        image = self._find_image() if self._screen is not None else None
        if image is None:
            self._write("The invite cannot be accepted automatically (its template is missing): someone has to accept it on this PC", "WARNING")
            return
        self._image = image
        self._write("The invite is accepted automatically once it is on screen")

    async def attempt(self) -> None:
        """One try at accepting a pending invite; the hold runner calls this every few seconds."""
        if self._image is None:
            return
        if not await asyncio.to_thread(self._screen.screen_visible, self._image):
            return
        self._write("The invite is on screen, pressing Enter to accept it")
        self._press_enter()

    def close(self) -> None:
        """Called when the wait for the invite is over."""
        self._image = None
