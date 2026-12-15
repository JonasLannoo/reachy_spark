"""Host network helpers (the console runs with host networking)."""

from __future__ import annotations

import fcntl
import socket
import struct

_SKIP_PREFIXES = ("lo", "docker", "br-", "veth", "virbr", "tailscale", "zt")
_SIOCGIFADDR = 0x8915


def host_ipv4_addresses() -> list[dict[str, str]]:
    """IPv4 address of every LAN-facing interface (Docker bridges and loopback skipped)."""
    result = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _, name in socket.if_nameindex():
            if name.startswith(_SKIP_PREFIXES):
                continue
            try:
                packed = fcntl.ioctl(s.fileno(), _SIOCGIFADDR, struct.pack("256s", name[:15].encode()))
            except OSError:
                continue  # interface without an IPv4 address
            result.append({"interface": name, "address": socket.inet_ntoa(packed[20:24])})
    return result


def source_address_towards(host: str) -> str | None:
    """The local address the kernel would use to reach ``host`` (no packet is sent).

    A robot (or simulator) on this machine itself gets the matching LAN address.
    """
    if host in {a["address"] for a in host_ipv4_addresses()}:
        return host
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((host, 9))
            return s.getsockname()[0]
    except OSError:
        return None
