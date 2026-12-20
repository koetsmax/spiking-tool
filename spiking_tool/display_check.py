"""Can this PC's screen be captured right now? Checked at startup and before every hold.

Screen matching grabs the desktop, which only works with an unlocked session and an
active display (a real monitor or a virtual display driver). The Windows calls are
imported lazily so the evaluation logic can be tested anywhere.
"""

from __future__ import annotations

from dataclasses import dataclass

UOI_NAME = 2
DISPLAY_DEVICE_ACTIVE = 0x00000001

_VIRTUAL_DISPLAY_MARKERS = (
    "virtual display",
    "vdd",
    "idd",
    "indirect display",
    "parsec",
    "usbmmidd",
)


@dataclass(frozen=True)
class DisplayDiagnostics:
    session_locked: bool
    input_desktop: str
    primary_width: int
    primary_height: int
    monitor_count: int
    active_displays: tuple[str, ...]
    grab_ok: bool
    grab_error: str = ""

    @property
    def virtual_display_detected(self) -> bool:
        return any(marker in display.lower() for display in self.active_displays for marker in _VIRTUAL_DISPLAY_MARKERS)

    @property
    def problem(self) -> str:
        """Empty when the screen can be used, otherwise what is wrong, most likely cause first."""
        if self.session_locked:
            return f"the Windows session is locked or not on the user desktop (desktop={self.input_desktop})"
        if self.monitor_count < 1 or not self.active_displays:
            return "no active display (is the virtual display driver enabled?)"
        if self.primary_width < 800 or self.primary_height < 600:
            return f"primary display is only {self.primary_width}x{self.primary_height}"
        if not self.grab_ok:
            return f"screen capture failed ({self.grab_error or 'unknown error'})"
        return ""

    @property
    def ok(self) -> bool:
        return not self.problem

    def summary(self) -> str:
        parts = [
            f"desktop={self.input_desktop}",
            "locked" if self.session_locked else "unlocked",
            f"primary={self.primary_width}x{self.primary_height}",
            f"monitors={self.monitor_count}",
            f"grab={'ok' if self.grab_ok else 'FAILED'}",
        ]
        if self.virtual_display_detected:
            parts.append("virtual_display=detected")
        if self.active_displays:
            parts.append(f"displays={'; '.join(self.active_displays[:3])}")
        if self.grab_error:
            parts.append(f"grab_error={self.grab_error}")
        return ", ".join(parts)


def _input_desktop_name() -> tuple[str, bool]:
    import ctypes

    user32 = ctypes.windll.user32
    hdesk = user32.OpenInputDesktop(0, False, 0)
    if not hdesk:
        return ("<unavailable>", True)
    try:
        needed = ctypes.c_ulong()
        user32.GetUserObjectInformationW(hdesk, UOI_NAME, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            return ("<unknown>", True)
        buffer = ctypes.create_unicode_buffer(needed.value)
        user32.GetUserObjectInformationW(hdesk, UOI_NAME, buffer, needed.value, ctypes.byref(needed))
        name = buffer.value or "<unknown>"
        return (name, name.lower() != "default")
    finally:
        user32.CloseDesktop(hdesk)


def _active_display_names() -> list[str]:
    import win32api

    names: list[str] = []
    device_index = 0
    while True:
        try:
            adapter = win32api.EnumDisplayDevices(None, device_index)
        except win32api.error:
            break
        device_index += 1
        if not adapter.DeviceName:
            continue
        monitor_index = 0
        while True:
            try:
                monitor = win32api.EnumDisplayDevices(adapter.DeviceName, monitor_index)
            except win32api.error:
                break
            monitor_index += 1
            if monitor.StateFlags & DISPLAY_DEVICE_ACTIVE:
                label = monitor.DeviceString or monitor.DeviceName
                if label and label not in names:
                    names.append(label)
    return names


def _test_grab() -> tuple[bool, str]:
    """Grab through pyautogui, the same path screen matching uses."""
    try:
        import pyautogui

        pyautogui.screenshot(region=(0, 0, 64, 64))
        return True, ""
    except OSError as exc:
        return False, str(exc)
    except Exception as exc:  # pylint: disable=broad-except
        return False, f"{type(exc).__name__}: {exc}"


def collect_display_diagnostics() -> DisplayDiagnostics:
    import win32api
    import win32con

    input_desktop, session_locked = _input_desktop_name()
    grab_ok, grab_error = _test_grab()
    return DisplayDiagnostics(
        session_locked=session_locked,
        input_desktop=input_desktop,
        primary_width=int(win32api.GetSystemMetrics(win32con.SM_CXSCREEN)),
        primary_height=int(win32api.GetSystemMetrics(win32con.SM_CYSCREEN)),
        monitor_count=int(win32api.GetSystemMetrics(win32con.SM_CMONITORS)),
        active_displays=tuple(_active_display_names()),
        grab_ok=grab_ok,
        grab_error=grab_error,
    )


def check_display() -> tuple[bool, str]:
    """(ok, problem). Never raises: a check that cannot run counts as a failed check."""
    try:
        diagnostics = collect_display_diagnostics()
    except Exception as exc:  # pylint: disable=broad-except
        return False, f"display check could not run ({type(exc).__name__}: {exc})"
    return diagnostics.ok, diagnostics.problem
