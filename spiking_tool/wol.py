"""Wake-on-LAN magic packets."""

from __future__ import annotations

import re
import socket

DEFAULT_BROADCAST = "255.255.255.255"
DEFAULT_PORT = 9

_MAC_SEPARATORS = re.compile(r"[\s:.\-]")


def normalize_mac(mac: str) -> str:
    """Return ``mac`` as 12 lowercase hex digits, or raise ``ValueError``."""
    digits = _MAC_SEPARATORS.sub("", str(mac)).lower()
    if len(digits) != 12 or any(char not in "0123456789abcdef" for char in digits):
        raise ValueError(f"Invalid MAC address: {mac!r}")
    if digits in ("000000000000", "ffffffffffff"):
        raise ValueError(f"Unusable MAC address: {mac!r}")
    return digits


def format_mac(mac: str) -> str:
    digits = normalize_mac(mac)
    return ":".join(digits[index : index + 2] for index in range(0, 12, 2))


def build_magic_packet(mac: str) -> bytes:
    """Six 0xFF bytes followed by the MAC address sixteen times."""
    return b"\xff" * 6 + bytes.fromhex(normalize_mac(mac)) * 16


def send_magic_packet(mac: str, *, broadcast: str = DEFAULT_BROADCAST, port: int = DEFAULT_PORT, repeats: int = 3, interface: str = "") -> None:
    """
    Broadcast a magic packet. There is never a reply; the PC connecting is the only proof.

    A broadcast stays inside its own network. With ``interface`` the packet leaves through
    that network interface instead of the one the default route uses, which is how a server
    with a second interface in the hold PCs' VLAN reaches them (Linux only).
    """
    packet = build_magic_packet(mac)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        if interface:
            bind_to_device = getattr(socket, "SO_BINDTODEVICE", None)
            if bind_to_device is None:
                raise OSError(f"sending through a chosen interface ({interface}) is only possible on Linux")
            sock.setsockopt(socket.SOL_SOCKET, bind_to_device, interface.encode() + b"\0")
        for _ in range(max(1, repeats)):
            sock.sendto(packet, (broadcast or DEFAULT_BROADCAST, port))


def interface_exists(name: str) -> bool:
    try:
        socket.if_nametoindex(name)
        return True
    except OSError:
        return False
