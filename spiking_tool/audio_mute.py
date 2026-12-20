"""Keeping a hold PC silent.

A hold PC runs the game with nobody there, and the game's sound would come out of whatever
this PC plays sound on, at whatever volume was left. So every audio output Windows has in
use is muted. Windows remembers the mute per output, and which outputs exist changes with
the session (inside Remote Desktop there is only the remote one; this PC's own appear when
the desktop comes back to it), so the client mutes again whenever that happens.

Windows only: talks to the Core Audio COM interfaces through ctypes, nothing to install.
"""

from __future__ import annotations

import contextlib
import ctypes
import uuid
from dataclasses import dataclass, field
from typing import Callable, ContextManager, Iterable, Iterator, Optional, Protocol


class Output(Protocol):
    def is_muted(self) -> bool: ...

    def mute(self) -> None: ...


@dataclass
class MuteResult:
    total: int = 0  # audio outputs in use
    muted: int = 0  # of those, how many were still audible and are muted now
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def mute_outputs(open_outputs: Optional[Callable[[], ContextManager[Iterable[Output]]]] = None) -> MuteResult:
    """Mute every audio output in use. Never raises: what went wrong is in ``errors``."""
    result = MuteResult()
    try:
        with (open_outputs or _windows_outputs)() as outputs:
            for output in outputs:
                result.total += 1
                try:
                    if not output.is_muted():
                        output.mute()
                        result.muted += 1
                except OSError as error:
                    result.errors.append(str(error))
    except (OSError, AttributeError) as error:  # AttributeError: not on Windows
        result.errors.append(str(error))
    return result


# --- Windows -------------------------------------------------------------------------------

_CLSID_DEVICE_ENUMERATOR = "BCDE0395-E52F-467C-8E3D-C4579291692E"
_IID_DEVICE_ENUMERATOR = "A95664D2-9614-4F35-A746-DE8DB63617E6"
_IID_ENDPOINT_VOLUME = "5CDF2C82-841E-4546-9722-0CF74078229A"
_CLSCTX_ALL = 23
_RENDER = 0  # EDataFlow.eRender: outputs
_DEVICE_STATE_ACTIVE = 1
_RPC_E_CHANGED_MODE = -2147417850  # COM is already set up differently on this thread; usable as it is
# Positions in each interface's method table (the first three are IUnknown's).
_RELEASE = 2
_ENUM_AUDIO_ENDPOINTS = 3  # IMMDeviceEnumerator
_GET_COUNT = 3  # IMMDeviceCollection
_ITEM = 4
_ACTIVATE = 3  # IMMDevice
_SET_MUTE = 14  # IAudioEndpointVolume
_GET_MUTE = 15


class _Guid(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


def _guid(text: str) -> _Guid:
    return _Guid.from_buffer_copy(uuid.UUID(text).bytes_le)


def _call(pointer: ctypes.c_void_p, index: int, what: str, *typed_arguments) -> None:
    """Call method ``index`` of a COM object; ``typed_arguments`` are (ctypes type, value) pairs."""
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    prototype = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *(kind for kind, _ in typed_arguments))  # type: ignore[attr-defined]
    result = prototype(table[index])(pointer, *(value for _, value in typed_arguments))
    if result < 0:
        raise OSError(f"{what} failed (0x{result & 0xFFFFFFFF:08X})")


def _release(pointer: ctypes.c_void_p) -> None:
    if pointer:
        table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table[_RELEASE])(pointer)  # type: ignore[attr-defined]


class _WindowsOutput:
    def __init__(self, volume: ctypes.c_void_p) -> None:
        self._volume = volume

    def is_muted(self) -> bool:
        muted = ctypes.c_int(0)
        _call(self._volume, _GET_MUTE, "Reading the mute of an audio output", (ctypes.POINTER(ctypes.c_int), ctypes.byref(muted)))
        return bool(muted.value)

    def mute(self) -> None:
        _call(self._volume, _SET_MUTE, "Muting an audio output", (ctypes.c_int, 1), (ctypes.c_void_p, None))


class _UnreachableOutput:
    def __init__(self, error: OSError) -> None:
        self._error = error

    def is_muted(self) -> bool:
        raise self._error

    def mute(self) -> None:
        raise self._error


@contextlib.contextmanager
def _windows_outputs() -> Iterator[list[Output]]:
    ole32 = ctypes.windll.ole32  # type: ignore[attr-defined]
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [ctypes.POINTER(_Guid), ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_Guid), ctypes.POINTER(ctypes.c_void_p)]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None

    started = ole32.CoInitializeEx(None, 0)
    if started < 0 and started != _RPC_E_CHANGED_MODE:
        raise OSError(f"COM could not be started (0x{started & 0xFFFFFFFF:08X})")
    held: list[ctypes.c_void_p] = []  # everything to release, in the order it was obtained
    try:
        enumerator = ctypes.c_void_p()
        created = ole32.CoCreateInstance(ctypes.byref(_guid(_CLSID_DEVICE_ENUMERATOR)), None, _CLSCTX_ALL, ctypes.byref(_guid(_IID_DEVICE_ENUMERATOR)), ctypes.byref(enumerator))
        if created < 0:
            raise OSError(f"The Windows audio devices could not be opened (0x{created & 0xFFFFFFFF:08X})")
        held.append(enumerator)

        devices = ctypes.c_void_p()
        _call(
            enumerator,
            _ENUM_AUDIO_ENDPOINTS,
            "Listing the audio outputs",
            (ctypes.c_int, _RENDER),
            (ctypes.c_uint32, _DEVICE_STATE_ACTIVE),
            (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(devices)),
        )
        held.append(devices)
        count = ctypes.c_uint(0)
        _call(devices, _GET_COUNT, "Counting the audio outputs", (ctypes.POINTER(ctypes.c_uint), ctypes.byref(count)))

        outputs: list[Output] = []
        for index in range(count.value):
            try:
                device = ctypes.c_void_p()
                _call(devices, _ITEM, "Opening an audio output", (ctypes.c_uint, index), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(device)))
                held.append(device)
                volume = ctypes.c_void_p()
                _call(
                    device,
                    _ACTIVATE,
                    "Opening the volume of an audio output",
                    (ctypes.POINTER(_Guid), ctypes.byref(_guid(_IID_ENDPOINT_VOLUME))),
                    (ctypes.c_uint32, _CLSCTX_ALL),
                    (ctypes.c_void_p, None),
                    (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(volume)),
                )
                held.append(volume)
                outputs.append(_WindowsOutput(volume))
            except OSError as error:
                outputs.append(_UnreachableOutput(error))  # reported, and the others are still muted
        yield outputs
    finally:
        for pointer in reversed(held):
            _release(pointer)
        if started >= 0:
            ole32.CoUninitialize()
