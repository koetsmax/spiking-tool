"""Find this PC's MAC and broadcast address, which the server needs for Wake-on-LAN."""

from __future__ import annotations

import ipaddress
import socket
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import urlsplit


def local_ip_towards(url: str) -> str:
    """The local IPv4 address the PC uses to reach the server ("" if it cannot be worked out)."""
    parts = urlsplit(url if "//" in url else f"//{url}")
    host = parts.hostname
    if not host:
        return ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        # Connecting a UDP socket sends nothing; it only asks the OS which interface it would use.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((host, port))
            return sock.getsockname()[0]
    except OSError:
        return ""


def _is_mac(address: str) -> bool:
    digits = address.replace("-", "").replace(":", "").lower()
    return len(digits) == 12 and all(char in "0123456789abcdef" for char in digits) and digits not in ("000000000000", "ffffffffffff")


def pick_interface(local_ip: str, interfaces: Mapping[str, Iterable[Any]]) -> tuple[str, str]:
    """
    Return (mac, broadcast) of the interface that owns ``local_ip``.

    ``interfaces`` is what ``psutil.net_if_addrs()`` returns: per interface, entries with
    ``family``, ``address``, ``netmask`` and ``broadcast``. Either value is "" if unknown.
    """
    if not local_ip:
        return "", ""
    for addresses in interfaces.values():
        addresses = list(addresses)
        ipv4 = next((entry for entry in addresses if entry.family == socket.AF_INET and entry.address == local_ip), None)
        if ipv4 is None:
            continue
        mac = next((entry.address for entry in addresses if entry.family != socket.AF_INET and _is_mac(str(entry.address))), "")
        broadcast = getattr(ipv4, "broadcast", None) or ""
        if not broadcast and getattr(ipv4, "netmask", None):
            try:
                broadcast = str(ipaddress.IPv4Network(f"{local_ip}/{ipv4.netmask}", strict=False).broadcast_address)
            except ValueError:
                broadcast = ""
        return mac.replace("-", ":").lower(), broadcast
    return "", ""


def wake_identity(url: str, interfaces: Optional[Mapping[str, Iterable[Any]]] = None) -> tuple[str, str]:
    """(mac, broadcast) of the network card this PC reaches the server with. Never raises."""
    try:
        if interfaces is None:
            import psutil

            interfaces = psutil.net_if_addrs()
        return pick_interface(local_ip_towards(url), interfaces)
    except Exception:  # pylint: disable=broad-except
        return "", ""
