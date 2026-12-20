"""Keeps a hold PC's desktop usable after a Remote Desktop visit.

When a Remote Desktop session is closed, Windows leaves the desktop "disconnected": nothing
is drawn, so the screen cannot be captured and the game gets no input. The usual fix is to
hand the session back to the PC's own screen (the console) with ``tscon``, which this does
by itself: it looks at the session's state every few seconds and, when it finds it
disconnected, reconnects it to the console. With that, Remote Desktop can be used on a hold
PC to look at it, and the PC carries on when the window is closed.

Handing the session back also unlocks it on the PC's own screen, which is what a hold PC
needs but not what a personal PC wants, so the client only starts this on hold PCs.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from typing import Callable, Optional

logger = logging.getLogger(__name__)

WTS_ACTIVE = 0
WTS_DISCONNECTED = 4
_WTS_CONNECT_STATE = 8
_WTS_CURRENT_SESSION = 0xFFFFFFFF
_SM_REMOTESESSION = 0x1000
_CREATE_NO_WINDOW = 0x08000000

POLL_SECONDS = 5.0
# After a failed hand-over, wait this long before trying again (and logging again).
RETRY_SECONDS = 60.0


def session_id() -> Optional[int]:
    """The Windows session this process runs in (None when it cannot be read)."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    kernel32.ProcessIdToSessionId.restype = wintypes.BOOL
    result = wintypes.DWORD()
    if not kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(result)):
        return None
    return int(result.value)


def connect_state() -> Optional[int]:
    """WTS_CONNECTSTATE_CLASS of this session: 0 active, 4 disconnected (None = unknown)."""
    import ctypes
    from ctypes import wintypes

    wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
    wtsapi32.WTSQuerySessionInformationW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
    wtsapi32.WTSQuerySessionInformationW.restype = wintypes.BOOL
    wtsapi32.WTSFreeMemory.argtypes = [ctypes.c_void_p]
    buffer = ctypes.c_void_p()
    size = wintypes.DWORD()
    if not wtsapi32.WTSQuerySessionInformationW(None, _WTS_CURRENT_SESSION, _WTS_CONNECT_STATE, ctypes.byref(buffer), ctypes.byref(size)):
        return None
    try:
        if not buffer.value or size.value < ctypes.sizeof(ctypes.c_int):
            return None
        return int(ctypes.cast(buffer, ctypes.POINTER(ctypes.c_int)).contents.value)
    finally:
        wtsapi32.WTSFreeMemory(buffer)


def is_remote_session() -> bool:
    """True while this desktop is shown through Remote Desktop instead of on the PC itself."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.user32.GetSystemMetrics(_SM_REMOTESESSION))  # type: ignore[attr-defined]
    except Exception:  # pylint: disable=broad-except
        return False


def reconnect_to_console(session: int) -> tuple[bool, str]:
    """Hand ``session`` back to the PC's own screen. Returns (worked, what tscon said)."""
    tscon = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "tscon.exe")
    completed = subprocess.run(
        [tscon, str(session), "/dest:console"],
        capture_output=True,
        timeout=30,
        creationflags=_CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        check=False,
    )
    output = " ".join((completed.stdout + completed.stderr).decode("oem" if sys.platform == "win32" else "utf-8", errors="replace").split())
    return completed.returncode == 0, output or f"exit code {completed.returncode}"


class ConsoleSessionKeeper:
    """Background thread that returns a disconnected session to the console."""

    def __init__(
        self,
        *,
        on_restored: Optional[Callable[[], None]] = None,
        read_state: Callable[[], Optional[int]] = connect_state,
        read_session: Callable[[], Optional[int]] = session_id,
        reconnect: Callable[[int], tuple[bool, str]] = reconnect_to_console,
        poll_seconds: float = POLL_SECONDS,
        retry_seconds: float = RETRY_SECONDS,
    ) -> None:
        self._on_restored = on_restored
        self._read_state = read_state
        self._read_session = read_session
        self._reconnect = reconnect
        self._poll_seconds = poll_seconds
        self._retry_seconds = retry_seconds
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="console-session", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def check_once(self) -> str:
        """One look at the session: "ok", "restored", "failed" or "unknown". Never raises."""
        try:
            state = self._read_state()
            if state is None:
                return "unknown"
            if state != WTS_DISCONNECTED:
                return "ok"
            session = self._read_session()
            if session is None:
                logger.warning("The desktop is disconnected, but its session number cannot be read; it stays disconnected")
                return "failed"
            worked, output = self._reconnect(session)
            if not worked:
                logger.warning("The desktop is disconnected and could not be handed back to this PC's screen (tscon: %s)", output)
                return "failed"
            logger.info("Remote Desktop was closed; the desktop is back on this PC's own screen")
        except Exception as error:  # pylint: disable=broad-except
            logger.warning("Could not check the desktop session (%s: %s)", type(error).__name__, error)
            return "failed"
        if self._on_restored is not None:
            try:
                self._on_restored()
            except Exception:  # pylint: disable=broad-except
                logger.exception("Follow-up after returning to the console failed")
        return "restored"

    def _run(self) -> None:
        while not self._stop.is_set():
            result = self.check_once()
            self._stop.wait(self._retry_seconds if result == "failed" else self._poll_seconds)
