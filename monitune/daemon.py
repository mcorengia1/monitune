"""Daemon: automatic mode scheduler, control socket and interface.

It is a single process running the GTK main loop. Reasons:

- The window is built once at startup and afterwards only shown or hidden.
  Launching Python and GTK every time the panel opens would add a very
  noticeable 300-400 ms to something that should feel instant.
- A single process is the exclusive owner of I2C access, so two DDC/CI
  conversations can never step on each other.
"""

from __future__ import annotations

import errno
import fcntl
import json
import logging
import os
import signal
import socket
import stat
import time

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

from .config import MODE_AUTO, MODE_MANUAL, MODE_PROFILE, Config  # noqa: E402
from .engine import ALL, Engine  # noqa: E402
from .ipc import (  # noqa: E402
    LOCK_PATH,
    MAX_REQUEST_BYTES,
    SOCKET_PATH,
    clear_stale_socket,
    take_request,
)
from .worker import Worker  # noqa: E402

log = logging.getLogger(__name__)

# How often the daemon wakes up to check whether there is work pending.
# It is shorter than `poll_seconds` so that, on resuming from suspend, the
# brightness is corrected right away instead of waiting a full cycle.
HEARTBEAT_SECONDS = 30

# A gap this much larger than the heartbeat means the clock jumped, which in
# practice means the machine was suspended. Used only when logind is not
# reachable to tell us properly.
SUSPEND_GAP_FACTOR = 3

# How long a connected client has to finish sending its request before it is
# dropped. Nothing blocks meanwhile: this is a timer, not a socket timeout.
CLIENT_DEADLINE_MS = 2000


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
        self._status: dict = {"monitors": [], "profiles": self.engine.profiles_snapshot()}
        # Seeded with the current time, not zero: the first heartbeat would
        # otherwise measure the gap since the epoch and call it a resume.
        self._last_tick = time.time()
        self._server: socket.socket | None = None
        self._settings = None
        self._lock_fd: int | None = None
        self._clients: dict[int, dict] = {}
        self._sleep_subscription = 0

        from .ui.panel import Panel
        from .ui.tray import Tray

        self.panel = Panel(self)
        self.tray = Tray(self) if self.config["tray"].get("enabled", True) else None

    # ----------------------------------------------------------- life cycle

    def run(self) -> int:
        """Starts the socket, the scheduler and the main loop."""
        if not self._acquire_lock():
            log.error("A Monitune daemon is already running")
            return 1
        # The lock is ours, so any socket still sitting there is an orphan from
        # a daemon that did not shut down cleanly.
        clear_stale_socket()

        if not self._start_server():
            self._release_lock()
            return 1

        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self.quit)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self.quit)

        # The initial detection runs in the background so it does not delay the
        # startup of the graphical session.
        self._submit(self._initial_scan)
        GLib.timeout_add_seconds(HEARTBEAT_SECONDS, self._on_heartbeat)
        self._watch_for_resume()

        log.info("Monitune listening on %s", SOCKET_PATH)
        Gtk.main()
        return 0

    # ------------------------------------------------------------ single copy

    def _acquire_lock(self) -> bool:
        """Takes the exclusive daemon lock, or reports that it is already held.

        A lock file rather than "ask the socket whether anyone answers": the
        check and the bind were two separate steps, so two daemons starting at
        the same moment could both decide the way was clear. flock settles it in
        one atomic operation.
        """
        try:
            LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(LOCK_PATH), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            log.error("Could not open the lock file %s: %s", LOCK_PATH, exc)
            return False

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return False
            log.error("Could not lock %s: %s", LOCK_PATH, exc)
            return False

        # Recorded for diagnosing a stale lock; the flock itself is what counts.
        os.truncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._lock_fd = fd
        return True

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            # Closing the descriptor releases the flock.
            os.close(self._lock_fd)
            self._lock_fd = None

    def _initial_scan(self) -> None:
        self.engine.sync()
        self.engine.tick()
        self._last_tick = time.time()

    def quit(self, *_args) -> bool:
        log.info("Shutting Monitune down")
        for fd in list(self._clients):
            self._close_client(fd)
        if self._server is not None:
            self._server.close()
        SOCKET_PATH.unlink(missing_ok=True)
        self.worker.stop()
        self._release_lock()
        Gtk.main_quit()
        return False

    # ----------------------------------------------------------- suspend

    def _watch_for_resume(self) -> None:
        """Subscribes to logind's sleep signal, if the system bus is reachable.

        A monitor can come back from suspend showing whatever its firmware
        defaults to, and `apply` skips writing when the target still matches
        what we last set. Knowing a resume happened is what lets us write
        anyway. The clock-jump check in the heartbeat covers the case where
        this subscription is unavailable.
        """
        try:
            from gi.repository import Gio

            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            self._sleep_subscription = bus.signal_subscribe(
                "org.freedesktop.login1",
                "org.freedesktop.login1.Manager",
                "PrepareForSleep",
                "/org/freedesktop/login1",
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_prepare_for_sleep,
            )
            log.debug("Subscribed to logind's PrepareForSleep")
        except Exception as exc:  # no system bus, no logind, no Gio
            log.info("Could not subscribe to logind (%s); using the clock instead", exc)

    def _on_prepare_for_sleep(self, _bus, _sender, _path, _iface, _signal, params) -> None:
        # The signal fires twice: True on the way down, False on the way back.
        going_to_sleep = params.unpack()[0] if params else False
        if going_to_sleep:
            return
        log.info("Resumed from suspend; reapplying the brightness")
        self._after_resume()

    def _after_resume(self) -> None:
        """Forces a full reapply because the monitors may have reset themselves."""
        self._last_tick = time.time()

        def refresh() -> None:
            self.engine.invalidate_applied()
            self.engine.tick()

        self._submit(refresh)

    # ---------------------------------------------------------------- socket

    @staticmethod
    def _runtime_dir_is_private() -> bool:
        """True if the directory holding the socket is ours and ours alone.

        Matters for the `/tmp` fallback used when there is no XDG_RUNTIME_DIR:
        there, another local user could have created the directory first.
        """
        directory = SOCKET_PATH.parent
        try:
            info = directory.stat()
        except OSError as exc:
            log.error("Could not inspect %s: %s", directory, exc)
            return False

        if info.st_uid != os.getuid():
            log.error("%s belongs to uid %s, not to you", directory, info.st_uid)
            return False
        if stat.S_IMODE(info.st_mode) & 0o077:
            log.error("%s is accessible to other users; refusing to use it", directory)
            return False
        return True

    def _start_server(self) -> bool:
        try:
            SOCKET_PATH.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        except OSError as exc:
            log.error("Could not create %s: %s", SOCKET_PATH.parent, exc)
            return False

        if not self._runtime_dir_is_private():
            return False

        try:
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
        """Accepts a client and hands it its own watch.

        Nothing is read here. Reading inline used to block the GTK loop for up
        to two seconds whenever a client connected and then said nothing, which
        froze the panel along with it.
        """
        if self._server is None:
            return False
        try:
            client, _ = self._server.accept()
        except OSError:
            return True

        client.setblocking(False)
        fd = client.fileno()
        state = {"socket": client, "buffer": b"", "watch": 0, "deadline": 0}
        state["watch"] = GLib.io_add_watch(
            fd,
            GLib.PRIORITY_DEFAULT,
            GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
            self._on_client_ready,
        )
        state["deadline"] = GLib.timeout_add(
            CLIENT_DEADLINE_MS, self._on_client_deadline, fd
        )
        self._clients[fd] = state
        return True  # keep listening

    def _on_client_ready(self, fd, condition) -> bool:
        """Reads what has arrived; answers only once a full request is there."""
        state = self._clients.get(fd)
        if state is None:
            return False

        # This callback never runs again once it returns False, so the watch id
        # is cleared up front: _close_client must not remove the source that is
        # still dispatching.
        state["watch"] = 0

        if condition & (GLib.IO_HUP | GLib.IO_ERR):
            self._close_client(fd)
            return False

        try:
            chunk = state["socket"].recv(MAX_REQUEST_BYTES)
        except BlockingIOError:
            state["watch"] = GLib.io_add_watch(
                fd,
                GLib.PRIORITY_DEFAULT,
                GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
                self._on_client_ready,
            )
            return False
        except OSError:
            self._close_client(fd)
            return False

        if not chunk:  # the client hung up before finishing
            self._close_client(fd)
            return False

        state["buffer"] += chunk
        if len(state["buffer"]) > MAX_REQUEST_BYTES:
            log.warning("Dropping an oversized request")
            self._close_client(fd)
            return False

        try:
            request, _rest = take_request(state["buffer"])
        except ValueError as exc:  # JSONDecodeError is one of these
            self._respond(fd, {"ok": False, "error": f"malformed request: {exc}"})
            return False

        if request is None:
            # Only part of the request arrived: keep the watch alive and wait
            # for the rest instead of blocking on it.
            state["watch"] = GLib.io_add_watch(
                fd,
                GLib.PRIORITY_DEFAULT,
                GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
                self._on_client_ready,
            )
            return False

        try:
            response = self._handle(request)
        except Exception as exc:  # never let a command bring the daemon down
            log.exception("Error while processing a command")
            response = {"ok": False, "error": str(exc)}
        self._respond(fd, response)
        return False

    def _on_client_deadline(self, fd) -> bool:
        """Drops a client that connected and never sent a complete request."""
        if fd in self._clients:
            log.debug("A client ran out of time before sending a request")
            self._close_client(fd)
        return False

    def _respond(self, fd: int, response: dict) -> None:
        state = self._clients.get(fd)
        if state is None:
            return
        try:
            state["socket"].sendall((json.dumps(response) + "\n").encode())
        except OSError:
            pass
        self._close_client(fd)

    def _close_client(self, fd: int) -> None:
        """Drops a client and both of its GLib sources.

        A watch callback that is about to return False zeroes its own id first,
        so the source it is still dispatching from is not removed twice.
        """
        state = self._clients.pop(fd, None)
        if state is None:
            return
        for source in ("watch", "deadline"):
            if state[source]:
                try:
                    GLib.source_remove(state[source])
                except (ValueError, GLib.Error):
                    pass
        try:
            state["socket"].close()
        except OSError:
            pass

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
        if elapsed > HEARTBEAT_SECONDS * SUSPEND_GAP_FACTOR:
            # The timer should have fired long before this. The machine was
            # asleep, so the monitors may have reset themselves. If logind told
            # us already this is harmless: the reapply simply runs once.
            log.info("The clock jumped %.0fs; assuming a resume", elapsed)
            self._after_resume()
            return True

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
        """What applying this profile would mean right now.

        For a dynamic profile that is its schedule read at the current time, so
        the panel can preview the value before the change is applied.
        """
        value = self.config.profile_value(name, self.engine.now())
        return 50 if value is None else int(value)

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

    def apply_change(
        self, target, mode, value=None, profile=None, revert=None,
        temp_mode=None, temp_value=None,
    ) -> None:
        """Applies what was chosen in a panel tab.

        Brightness and colour temperature travel as one job, so a single "Save
        and apply" reaches the monitors in one round and refreshes the panel
        once.
        """
        steps = []
        if mode == MODE_PROFILE and profile:
            steps.append(lambda: self.engine.set_profile(target, profile, revert))
        elif mode == MODE_MANUAL and value is not None:
            steps.append(lambda: self.engine.set_manual(target, int(value), revert))
        elif mode == MODE_AUTO:
            steps.append(lambda: self.engine.set_auto(target))

        if temp_mode == MODE_MANUAL and temp_value is not None:
            steps.append(lambda: self.engine.set_temperature(target, int(temp_value), revert))
        elif temp_mode == MODE_AUTO:
            steps.append(lambda: self.engine.set_temperature_auto(target))

        if steps:
            self._submit(lambda: [step() for step in steps])

    def reset_color_calibration(self, key: str) -> None:
        self._submit(lambda: self.engine.reset_color_calibration(key))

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
