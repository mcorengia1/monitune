"""Daemon: automatic mode scheduler, control socket and interface.

It is a single process running the GTK main loop. Reasons:

- The window is built once at startup and afterwards only shown or hidden.
  Launching Python and GTK every time the panel opens would add a very
  noticeable 300-400 ms to something that should feel instant.
- A single process is the exclusive owner of I2C access, so two DDC/CI
  conversations can never step on each other.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import time

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

from .config import MODE_AUTO, MODE_MANUAL, MODE_PROFILE, Config  # noqa: E402
from .engine import ALL, Engine  # noqa: E402
from .ipc import SOCKET_PATH, clear_stale_socket, is_running  # noqa: E402
from .worker import Worker  # noqa: E402

log = logging.getLogger(__name__)

# How often the daemon wakes up to check whether there is work pending.
# It is shorter than `poll_seconds` so that, on resuming from suspend, the
# brightness is corrected right away instead of waiting a full cycle.
HEARTBEAT_SECONDS = 30


class Daemon:
    """Global application state and the entry point of the interface."""

    def __init__(self):
        # Identity for the window manager: without this the windows show up as
        # "-c" (how Python is invoked) instead of Monitune.
        GLib.set_prgname("monitune")
        GLib.set_application_name("Monitune")

        self.config = Config.load()
        self.engine = Engine(self.config)
        self.worker = Worker()
        self._status: dict = {"monitors": [], "profiles": dict(self.config.profiles)}
        self._last_tick = 0.0
        self._server: socket.socket | None = None
        self._settings = None

        from .ui.panel import Panel
        from .ui.tray import Tray

        self.panel = Panel(self)
        self.tray = Tray(self) if self.config["tray"].get("enabled", True) else None

    # ----------------------------------------------------------- life cycle

    def run(self) -> int:
        """Starts the socket, the scheduler and the main loop."""
        if is_running():
            log.error("A Monitune daemon is already running")
            return 1
        clear_stale_socket()

        if not self._start_server():
            return 1

        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self.quit)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self.quit)

        # The initial detection runs in the background so it does not delay the
        # startup of the graphical session.
        self._submit(self._initial_scan)
        GLib.timeout_add_seconds(HEARTBEAT_SECONDS, self._on_heartbeat)

        log.info("Monitune listening on %s", SOCKET_PATH)
        Gtk.main()
        return 0

    def _initial_scan(self) -> None:
        self.engine.sync()
        self.engine.tick()
        self._last_tick = time.time()

    def quit(self, *_args) -> bool:
        log.info("Shutting Monitune down")
        if self._server is not None:
            self._server.close()
        SOCKET_PATH.unlink(missing_ok=True)
        self.worker.stop()
        Gtk.main_quit()
        return False

    # ---------------------------------------------------------------- socket

    def _start_server(self) -> bool:
        try:
            SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(SOCKET_PATH))
            os.chmod(SOCKET_PATH, 0o600)
            server.listen(8)
            server.setblocking(False)
        except OSError as exc:
            log.error("Could not open the socket %s: %s", SOCKET_PATH, exc)
            return False

        self._server = server
        GLib.io_add_watch(
            server.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN, self._on_connection
        )
        return True

    def _on_connection(self, _fd, _condition) -> bool:
        if self._server is None:
            return False
        try:
            client, _ = self._server.accept()
        except OSError:
            return True

        try:
            client.settimeout(2.0)
            raw = client.recv(65536).decode().strip()
            request = json.loads(raw) if raw else {}
            response = self._handle(request)
        except (OSError, json.JSONDecodeError) as exc:
            response = {"ok": False, "error": str(exc)}
        except Exception as exc:  # never let a command bring the daemon down
            log.exception("Error while processing a command")
            response = {"ok": False, "error": str(exc)}

        try:
            client.sendall((json.dumps(response) + "\n").encode())
        except OSError:
            pass
        finally:
            client.close()
        return True  # keep listening

    def _handle(self, request: dict) -> dict:
        """Processes a command. Anything touching hardware is queued and acked."""
        command = request.get("cmd", "")

        if command == "ping":
            return {"ok": True}
        if command == "status":
            return {"ok": True, "status": self._status}
        if command == "toggle":
            self.toggle_panel()
            return {"ok": True}
        if command == "show":
            self.panel.show_panel()
            return {"ok": True}
        if command == "hide":
            self.panel.hide_panel()
            return {"ok": True}
        if command == "settings":
            self.open_settings()
            return {"ok": True}
        if command == "sync":
            self.sync()
            return {"ok": True, "queued": True}
        if command == "adjust":
            self.adjust(request.get("target", ALL), int(request.get("delta", 0)))
            return {"ok": True, "queued": True}
        if command == "set":
            return self._handle_set(request)
        if command == "quit":
            GLib.idle_add(self.quit)
            return {"ok": True}
        return {"ok": False, "error": f"unknown command: {command!r}"}

    def _handle_set(self, request: dict) -> dict:
        target = request.get("target", ALL)
        mode = request.get("mode")
        revert = request.get("revert")

        if mode == MODE_PROFILE:
            name = request.get("profile")
            if name not in self.config.profiles:
                return {"ok": False, "error": f"profile {name!r} does not exist"}
            self.set_profile(target, name, revert)
        elif mode == MODE_MANUAL:
            self.apply_change(target, MODE_MANUAL, request.get("value"), None, revert)
        elif mode == MODE_AUTO:
            self.set_auto(target)
        else:
            return {"ok": False, "error": f"unknown mode: {mode!r}"}
        return {"ok": True, "queued": True}

    # ------------------------------------------------------------- scheduler

    def _on_heartbeat(self) -> bool:
        """Decides whether it is time to recompute the automatic brightness.

        Comparing against the wall clock (rather than trusting the timer alone)
        means the value is recomputed right after a resume: the sun kept moving
        while the machine slept.
        """
        elapsed = time.time() - self._last_tick
        if elapsed >= int(self.config["poll_seconds"]):
            self._last_tick = time.time()
            self._submit(self.engine.tick)
        return True  # repeat

    # ----------------------------------------------------------- queued work

    def _submit(self, func) -> None:
        """Queues a hardware operation and refreshes the interface afterwards."""

        def done(_result, error):
            if error is not None:
                self.engine.last_error = str(error)
                log.error("An operation failed: %s", error)
            self.refresh_ui()

        self.worker.submit(func, done)

    # ------------------------------------------------------- UI-facing (API)

    @property
    def status_snapshot_dict(self) -> dict:
        return self._status

    def status_snapshot(self) -> dict:
        return self._status

    def profile_value(self, name: str) -> int:
        return int(self.config.profiles.get(name, 50))

    def scroll_step(self) -> int:
        return int(self.config["tray"].get("scroll_step", 5))

    def scroll_target(self) -> str:
        return self.config["tray"].get("scroll_target", ALL)

    def save_config(self) -> None:
        self.config.save()

    def refresh_ui(self) -> bool:
        """Recomputes the state and pushes it to panel, icon and preferences."""
        self._status = self.engine.status()
        self.panel.rebuild(self._status)
        if self.tray is not None:
            self.tray.update(self._status)
        return False

    def sync(self) -> None:
        self._submit(self.engine.sync)

    def reapply(self) -> None:
        """Applies the brightness again after a configuration change."""
        self._submit(lambda: self.engine.apply_all(force=True))

    def apply_change(self, target, mode, value=None, profile=None, revert=None) -> None:
        """Applies what was chosen in a panel tab."""
        if mode == MODE_PROFILE and profile:
            self._submit(lambda: self.engine.set_profile(target, profile, revert))
        elif mode == MODE_MANUAL and value is not None:
            self._submit(lambda: self.engine.set_manual(target, int(value), revert))
        elif mode == MODE_AUTO:
            self._submit(lambda: self.engine.set_auto(target))

    def set_profile(self, target: str, name: str, revert=None) -> None:
        self._submit(lambda: self.engine.set_profile(target, name, revert))

    def set_auto(self, target: str) -> None:
        self._submit(lambda: self.engine.set_auto(target))

    def adjust(self, target: str, delta: int) -> None:
        self._submit(lambda: self.engine.adjust(target, delta))

    def toggle_panel(self) -> None:
        self.panel.toggle()

    def open_settings(self) -> None:
        from .ui.settings import SettingsWindow

        if self._settings is None:
            self._settings = SettingsWindow(self)
        self._settings.refresh()
        self._settings.present()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.environ.get("MONITUNE_LOG", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return Daemon().run()


if __name__ == "__main__":
    raise SystemExit(main())
