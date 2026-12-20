"""Hide the Windows console for background client processes."""

from __future__ import annotations

import sys


def hide_console_window() -> None:
    if sys.platform != "win32":
        return
    import ctypes

    hwnd = ctypes.windll.kernel32.GetConsoleWindow()  # type: ignore[attr-defined]
    if hwnd:
        ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE


def disable_quick_edit() -> None:
    """Stop a click in the console window from freezing the client.

    With QuickEdit on (the Windows default), clicking or selecting text in a console pauses
    the program until a key is pressed; a paused client drops its server connection.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        handle = kernel32.GetStdHandle(0xFFFFFFF6)  # STD_INPUT_HANDLE (-10)
        mode = wintypes.DWORD()
        if not handle or not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return
        quick_edit, extended_flags = 0x0040, 0x0080
        kernel32.SetConsoleMode(handle, (mode.value & ~quick_edit) | extended_flags)
    except Exception:  # pylint: disable=broad-except
        pass
