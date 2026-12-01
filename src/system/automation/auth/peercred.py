"""Read the Unix socket peer uid. Clients cannot supply this value."""

from __future__ import annotations

import socket
import struct
from typing import Any


def read_peer_uid(sock: Any) -> int | None:
    if sock is None:
        return None
    try:
        raw = sock.getsockopt(
            socket.SOL_SOCKET,
            socket.SO_PEERCRED,
            struct.calcsize("3i"),
        )
    except (OSError, AttributeError):
        return None
    _pid, uid, _gid = struct.unpack("3i", raw)
    return int(uid)
