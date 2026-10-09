"""Single-threaded worker for every DDC/CI operation.

Two reasons for it to exist:

- Each ddcutil call takes around 0.4s. Running them on the interface thread
  would freeze the window very visibly.
- Two simultaneous DDC/CI conversations on the same I2C bus corrupt each other.
  A single queue guarantees they never overlap.
"""

from __future__ import annotations

import logging
import queue
import threading
from typing import Callable

log = logging.getLogger(__name__)


class Worker:
    """Runs tasks one at a time on a separate thread."""

    def __init__(self, dispatch: Callable[[Callable], None] | None = None):
        # `dispatch` returns the result to the main thread. GLib.idle_add is the
        # default; another can be injected to allow testing without GTK.
        if dispatch is None:
            from gi.repository import GLib

            dispatch = GLib.idle_add
        self._dispatch = dispatch
        self._queue: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def submit(self, func: Callable, on_done: Callable | None = None) -> None:
        """Queues `func`; its result arrives at `on_done(result, error)`."""
        self._queue.put((func, on_done))

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                break
            func, on_done = item
            result: object = None
            error: Exception | None = None
            try:
                result = func()
            except Exception as exc:  # a task must never kill the worker
                error = exc
                log.exception("A worker task failed")
            if on_done is not None:
                self._dispatch(lambda cb=on_done, r=result, e=error: (cb(r, e), False)[1])

    def stop(self) -> None:
        self._queue.put(None)
