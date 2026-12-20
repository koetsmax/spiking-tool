"""Keeps a hold PC's desktop usable after a Remote Desktop visit.

When a Remote Desktop session is closed, Windows leaves the desktop "disconnected": nothing
is drawn, so the screen cannot be captured and the game gets no input. The usual fix is to
hand the session back to the PC's own screen (the console) with ``tscon``, which this does
by itself: it looks at the session's state every two seconds and, when it finds it
disconnected twice in a row, reconnects it to the console. A try that fails is repeated
after a few seconds. With that, Remote Desktop can be used on a hold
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

POLL_SECONDS = 2.0
# After a failed hand-back the next try comes quickly; the wait doubles up to the maximum.
RETRY_SECONDS = 3.0
MAX_RETRY_SECONDS = 30.0
# A session also reads "disconnected" for a moment while a Remote Desktop connection is
# being set up. Only a session that is still disconnected on the next look is handed back.
CONFIRM_SECONDS = 1.0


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
        max_retry_seconds: float = MAX_RETRY_SECONDS,
        confirm_seconds: float = CONFIRM_SECONDS,
    ) -> None:
        self._on_restored = on_restored
        self._read_state = read_state
        self._read_session = read_session
        self._reconnect = reconnect
        self._poll_seconds = poll_seconds
        self._retry_seconds = retry_seconds
        self._max_retry_seconds = max_retry_seconds
        self._confirm_seconds = confirm_seconds
        self._seen_disconnected = False
        self._failures = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="console-session", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def check_once(self) -> str:
        """One look at the session: "ok", "pending", "restored", "failed" or "unknown". Never raises."""
        try:
            state = self._read_state()
            if state != WTS_DISCONNECTED:
                self._seen_disconnected = False
                self._failures = 0
                return "unknown" if state is None else "ok"
            if not self._seen_disconnected:
                self._seen_disconnected = True
                return "pending"
            session = self._read_session()
            if session is None:
                self._failed("its session number cannot be read")
                return "failed"
            worked, output = self._reconnect(session)
            if not worked:
                self._failed(f"tscon: {output}")
                return "failed"
            logger.info("Remote Desktop was closed; the desktop is back on this PC's own screen%s", f" (after {self._failures} failed tries)" if self._failures else "")
            self._seen_disconnected = False
            self._failures = 0
        except Exception as error:  # pylint: disable=broad-except
            self._failed(f"{type(error).__name__}: {error}")
            return "failed"
        if self._on_restored is not None:
            try:
                self._on_restored()
            except Exception:  # pylint: disable=broad-except
                logger.exception("Follow-up after returning to the console failed")
        return "restored"

    def _failed(self, reason: str) -> None:
        self._failures += 1
        # The first failure of a row is worth a line; the retries after it are not.
        log = logger.warning if self._failures == 1 or self._failures % 10 == 0 else logger.debug
        log("The desktop is disconnected and could not be handed back to this PC's screen (%s); trying again shortly", reason)

    def next_wait(self, result: str) -> float:
        """How long to wait after ``check_once`` answered ``result``."""
        if result == "pending":
            return self._confirm_seconds
        if result == "failed":
            return min(self._max_retry_seconds, self._retry_seconds * 2 ** max(0, self._failures - 1))
        return self._poll_seconds

    def _run(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self.next_wait(self.check_once()))
