"""Canonical public origins used by the installer and settings contracts."""

import ipaddress
import re
from urllib.parse import urlsplit


def public_origin(value: str) -> str:
    if not isinstance(value, str) or any(
        char.isspace() or ord(char) < 32 or char in "?#\\" for char in value
    ):
        raise ValueError("Expected a public HTTP(S) origin")
    try:
        url = urlsplit(value)
        port = url.port
        if (
            url.scheme not in ("http", "https")
            or url.path not in ("", "/")
            or url.username is not None
            or not url.hostname
        ):
            raise ValueError
        host = url.hostname
        if ":" in host:
            host = f"[{ipaddress.IPv6Address(host).compressed}]"
        elif not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9.])?", host):
            raise ValueError
        if port == 0:
            raise ValueError
    except ValueError:
        raise ValueError("Expected a public HTTP(S) origin") from None
    origin = f"{url.scheme}://{host}"
    default_port = 443 if url.scheme == "https" else 80
    return f"{origin}:{port}" if port is not None and port != default_port else origin
