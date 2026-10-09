"""Communication protocol between the CLI and the daemon.

A unix socket carrying newline-terminated JSON messages. That is plenty for the
handful of commands involved, and it avoids any extra dependency.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

# A request is a single short JSON line. The ceiling is here so a client that
# never sends a newline cannot make the daemon buffer without bound.
MAX_REQUEST_BYTES = 65536

CONNECT_TIMEOUT = 5.0


def runtime_dir() -> Path:
    """Directory for the socket and the lock file.

    `XDG_RUNTIME_DIR` is already private to the user. The `/tmp` fallback is
    not, so it is created 0700: otherwise another local user could get there
    first and own the directory our socket lives in.
    """
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg)
    fallback = Path(f"/tmp/monitune-{os.getuid()}")
    try:
        fallback.mkdir(mode=0o700, exist_ok=True)
    except OSError:
        pass
    return fallback


RUNTIME_DIR = runtime_dir()
SOCKET_PATH = RUNTIME_DIR / "monitune.sock"
LOCK_PATH = RUNTIME_DIR / "monitune.lock"


class NotRunning(Exception):
    """No daemon is listening."""


def take_request(buffer: bytes) -> tuple[dict | None, bytes]:
    """Splits off the first complete request from `buffer`.

    Returns `(request, rest)`, with `request` None while no full line has
    arrived yet. Kept as a pure function so the framing can be tested without
    sockets or GTK: a request split across two packets is exactly the case the
    daemon used to get wrong.
    """
    newline = buffer.find(b"\n")
    if newline < 0:
        return None, buffer

    line, rest = buffer[:newline], buffer[newline + 1 :]
    text = line.decode(errors="replace").strip()
    if not text:
        return {}, rest
    return json.loads(text), rest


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
