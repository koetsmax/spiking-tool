"""Manual test: which route accepts an incoming game invite on this PC?

Auto holds need the hold PC to accept an invite with nobody at the keyboard. How Windows
lets you do that differs per setup, so try the routes here on a real hold PC and put the
one that works in config.toml as ``invite_accept``.

    python tools/manual/test_accept_invite.py guide
    python tools/manual/test_accept_invite.py "keys: win+g, wait 2, enter"

What to do:
  1. Start Sea of Thieves on this PC and leave it on the main menu, with the game focused.
  2. Start this script. It runs the route every 15 seconds for two minutes, which is
     exactly what the client does while a hold waits for its invite.
  3. From another account that is on a ship, invite this PC's account.
  4. Watch whether the game starts joining the ship, then press Ctrl+C.

Routes are described in sot/invite_accept.py. This sends real key presses; don't run it casually.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys


ATTEMPTS = 8
SECONDS_BETWEEN_ATTEMPTS = 15  # the same pace as spiking_tool/hold_runner.py


def _load_invite_accept():
    """Load the one file directly; importing the sot package would start nothing we need here."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "sot", "invite_accept.py")
    spec = importlib.util.spec_from_file_location("invite_accept", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


async def main(setting: str) -> int:
    invite_accept = _load_invite_accept()
    try:
        method, steps = invite_accept.parse_method(setting)
    except ValueError as error:
        print(f"Cannot use that route: {error}")
        return 2
    if method == invite_accept.METHOD_MANUAL:
        print("'manual' means a person accepts the invite; there is nothing to test.")
        return 2

    print(f"Route: {method}" + (f" ({len(steps)} steps)" if steps else ""))
    acceptor = invite_accept.InviteAcceptor(setting, log=lambda message, level: print(f"[{level}] {message}"))
    await acceptor.prepare()
    print("Click the game window now. Send the invite any time; press Ctrl+C when the game joins.")
    try:
        for remaining in range(10, 0, -1):
            print(f"First attempt in {remaining}...", end="\r")
            await asyncio.sleep(1)
        for attempt in range(1, ATTEMPTS + 1):
            print(f"Attempt {attempt} of {ATTEMPTS}: running the route          ")
            await acceptor.attempt()
            await asyncio.sleep(SECONDS_BETWEEN_ATTEMPTS)
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\nStopped.")
    answer = (await asyncio.to_thread(input, "Did the game start joining the ship? [y/n] ")).strip().lower()
    acceptor.close()
    if answer.startswith("y"):
        print(f'\nIt works. Put this line in config.toml on every hold PC:\n\n    invite_accept = "{setting}"\n')
        return 0
    print("\nNot this one. Try another route, and note what the invite pop-up says it wants (a key, a button to click).")
    return 1


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    try:
        sys.exit(asyncio.run(main(sys.argv[1])))
    except KeyboardInterrupt:
        sys.exit(1)
