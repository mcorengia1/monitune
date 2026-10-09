"""Communication protocol between the CLI and the daemon.

A unix socket carrying newline-terminated JSON messages. That is plenty for the
handful of commands involved, and it avoids any extra dependency.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

SOCKET_PATH = Path(
    os.environ.get("XDG_RUNTIME_DIR", f"/tmp/monitune-{os.getuid()}")
) / "monitune.sock"

CONNECT_TIMEOUT = 5.0


class NotRunning(Exception):
    """No daemon is listening."""


def send(payload: dict, timeout: float = CONNECT_TIMEOUT) -> dict:
    """Sends a command to the daemon and returns its answer."""
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(str(SOCKET_PATH))
    except (FileNotFoundError, ConnectionRefusedError, OSError) as exc:
        raise NotRunning(str(exc)) from exc

    try:
        client.sendall((json.dumps(payload) + "\n").encode())
        chunks = []
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if chunks[-1].endswith(b"\n"):
                break
        raw = b"".join(chunks).decode().strip()
        return json.loads(raw) if raw else {}
    except (OSError, json.JSONDecodeError) as exc:
        raise NotRunning(f"invalid answer from the daemon: {exc}") from exc
    finally:
        client.close()


def is_running() -> bool:
    """True if a live daemon is on the other end of the socket."""
    try:
        send({"cmd": "ping"}, timeout=2.0)
        return True
    except NotRunning:
        return False


def clear_stale_socket() -> None:
    """Removes the socket file if it was orphaned by a dead daemon."""
    if SOCKET_PATH.exists() and not is_running():
        SOCKET_PATH.unlink(missing_ok=True)
