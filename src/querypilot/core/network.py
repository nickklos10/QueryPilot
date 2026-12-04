from __future__ import annotations

from ipaddress import ip_address


def loopback_host(host: str) -> str:
    """Resolve localhost to a literal and require a loopback bind address."""
    if host.lower() == "localhost":
        return "127.0.0.1"
    try:
        address = ip_address(host)
        if address.is_loopback:
            return str(address)
    except ValueError:
        pass
    raise ValueError("Bind to a loopback address and use an authenticated gateway or tunnel for remote access.")
