"""Minimal outside bot for the spiking tool hold API (see docs/hold-api.md).

Requests one hold, prints every update, and releases the hold when you press Enter
(or straight away if the hold fails).

    pip install "python-socketio[asyncio_client]"
    HOLD_URL=https://example.invalid HOLD_API_KEY=... python hold_bot_example.py "Dana on Brig 4"
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid

import socketio

NAMESPACE = "/hold"
TERMINAL_STATES = ("done", "failed")


async def run(url: str, api_key: str, label: str) -> int:
    sio = socketio.AsyncClient()
    request_id = f"example-{uuid.uuid4().hex[:8]}"
    finished: asyncio.Future[dict] = asyncio.get_running_loop().create_future()

    @sio.on("hold_update", namespace=NAMESPACE)
    async def on_hold_update(update: dict) -> None:
        if update.get("request_id") != request_id:
            return
        line = f"[{update['state']}] attempt {update['attempt']}: {update['message']}"
        if update["state"] == "ready_for_invite":
            line += f"\n  >> invite the gamertag {update['gamertag']!r} before {update['invite_deadline_at']}"
        if update["state"] in TERMINAL_STATES:
            line += f" (reason: {update['reason']})"
            if not finished.done():
                finished.set_result(update)
        print(line)

    @sio.on("connect", namespace=NAMESPACE)
    async def on_connect() -> None:
        # Also runs after every reconnect: ask the server what it still knows about.
        sync = await sio.call("hold_sync", namespace=NAMESPACE)
        states = ", ".join(f"{hold['request_id']}={hold['state']}" for hold in sync["holds"]) or "none"
        print(f"Connected. Holds on the server: {states}")

    try:
        await sio.connect(url, auth={"api_key": api_key}, namespaces=[NAMESPACE])
    except socketio.exceptions.ConnectionError as error:
        print(f"Could not connect (wrong URL or API key?): {error}")
        return 1
    try:
        ack = await sio.call("hold_request", {"request_id": request_id, "for": label}, namespace=NAMESPACE)
        if not ack["accepted"]:
            print(f"Request refused: {ack['reason']} ({ack.get('message', '')})")
            return 1
        print(f"Request {request_id} accepted. Press Enter to release the hold.")

        wait_for_enter = asyncio.ensure_future(asyncio.to_thread(sys.stdin.readline))
        await asyncio.wait({wait_for_enter, finished}, return_when=asyncio.FIRST_COMPLETED)
        if not finished.done():
            await sio.call("hold_release", {"request_id": request_id}, namespace=NAMESPACE)
            await asyncio.wait_for(finished, timeout=10)
        return 0 if finished.result()["state"] == "done" else 1
    finally:
        await sio.disconnect()


def main() -> None:
    url = os.environ.get("HOLD_URL", "").strip()
    api_key = os.environ.get("HOLD_API_KEY", "").strip()
    if not url or not api_key:
        sys.exit("Set HOLD_URL and HOLD_API_KEY first.")
    label = " ".join(sys.argv[1:]) or "example hold"
    sys.exit(asyncio.run(run(url, api_key, label)))


if __name__ == "__main__":
    main()
