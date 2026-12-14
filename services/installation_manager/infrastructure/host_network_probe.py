"""Read network interfaces and test candidate binds inside the Docker host network.

Invoked by an already installed, pinned manager image with no mounts or Docker socket.
No connection is made and no listening socket is opened.
"""

import ctypes as c
import json
import socket
import sys
from ipaddress import ip_address


class Interface(c.Structure):
    pass


Interface._fields_ = [
    ("next", c.POINTER(Interface)),
    ("name", c.c_char_p),
    ("flags", c.c_uint),
    ("address", c.POINTER(c.c_ushort)),
]


def addresses() -> list[dict]:
    # Linux sockaddr_in and sockaddr_in6 have different offsets for the address.
    libc = c.CDLL(None, use_errno=True)
    head = c.POINTER(Interface)()
    if libc.getifaddrs(c.byref(head)):
        raise OSError(c.get_errno())
    result = []
    current = head
    try:
        while current:
            item = current.contents
            current = item.next
            if not item.address or not item.flags & 1:
                continue
            family = item.address[0]
            if family not in (socket.AF_INET, socket.AF_INET6):
                continue
            offset, size = (4, 4) if family == socket.AF_INET else (8, 16)
            raw = c.string_at(c.addressof(item.address.contents) + offset, size)
            address = ip_address(raw)
            if address.version == 6 and address.is_link_local:
                continue
            result.append({"name": item.name.decode(errors="replace"), "address": str(address)})
    finally:
        libc.freeifaddrs(head)
    return result


def probe(bindings: list) -> dict:
    result = {"interfaces": addresses(), "unavailable": []}
    for address, port in bindings:
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_STREAM) as test:
                if family == socket.AF_INET6:
                    test.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                test.bind((address, port))
        except OSError:
            result["unavailable"].append([address, port])
    return result


if __name__ == "__main__":
    sys.stdout.write(json.dumps(probe(json.loads(sys.argv[1]))))
