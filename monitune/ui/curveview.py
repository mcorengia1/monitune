"""The 24-hour curve of a dynamic profile, drawn.

A schedule is hard to read as a list of numbers and obvious as a shape, which
also makes the midnight wrap visible: the line leaves the right edge at the
same height it enters the left one.
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk  # noqa: E402

from ..schedule import MINUTES_PER_DAY, value_at  # noqa: E402

# Enough height to read the shape without crowding the editor below it.
HEIGHT = 120

# One sample every 10 minutes: smooth to the eye, cheap to draw.
SAMPLE_MINUTES = 10


class CurveView(Gtk.DrawingArea):
    """Draws a schedule as brightness against the time of day."""

    def __init__(self):
        super().__init__()
        self._points: list[tuple[int, int]] = []
        self._now: int | None = None
        self.set_size_request(-1, HEIGHT)
        self.connect("draw", self._on_draw)

    def set_points(self, points) -> None:
        self._points = list(points or [])
        self.queue_draw()

    def set_now(self, minute: int | None) -> None:
        self._now = minute
        self.queue_draw()

    # ------------------------------------------------------------------ draw

    def _on_draw(self, widget, cr) -> bool:
        width = widget.get_allocated_width()
        height = widget.get_allocated_height()
        pad_left, pad_right, pad_top, pad_bottom = 30, 8, 8, 18
        plot_w = max(1, width - pad_left - pad_right)
        plot_h = max(1, height - pad_top - pad_bottom)

        # Colours come from the GTK theme, so the graph follows a light or dark
        # desktop instead of hardcoding a palette.
        style = widget.get_style_context()
        fg = style.get_color(Gtk.StateFlags.NORMAL)

        def x_for(minute: float) -> float:
            return pad_left + plot_w * (minute / MINUTES_PER_DAY)

        def y_for(value: float) -> float:
            return pad_top + plot_h * (1.0 - value / 100.0)

        # Grid: every six hours, plus 0/50/100%.
        cr.set_line_width(1.0)
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.12)
        for hour in range(0, 25, 6):
            x = x_for(hour * 60)
            cr.move_to(x, pad_top)
            cr.line_to(x, pad_top + plot_h)
        for value in (0, 50, 100):
            y = y_for(value)
            cr.move_to(pad_left, y)
            cr.line_to(pad_left + plot_w, y)
        cr.stroke()

        # Axis labels
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.55)
        cr.set_font_size(9)
        for value in (0, 50, 100):
            cr.move_to(4, y_for(value) + 3)
            cr.show_text(f"{value}%")
        for hour in (0, 6, 12, 18):
            cr.move_to(x_for(hour * 60) + 2, height - 6)
            cr.show_text(f"{hour:02d}")

        if not self._points:
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.5)
            cr.move_to(pad_left + 8, pad_top + plot_h / 2)
            cr.show_text("No points yet")
            return False

        # The curve itself, sampled through the day.
        cr.set_line_width(2.0)
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.85)
        for index, minute in enumerate(range(0, MINUTES_PER_DAY + 1, SAMPLE_MINUTES)):
            value = value_at(self._points, min(minute, MINUTES_PER_DAY - 1))
            point = (x_for(minute), y_for(value))
            if index == 0:
                cr.move_to(*point)
            else:
                cr.line_to(*point)
        cr.stroke()

        # The points the user actually set.
        for minute, value in self._points:
            cr.arc(x_for(minute), y_for(value), 3.0, 0, 6.2832)
            cr.fill()

        # Where we are now.
        if self._now is not None:
            cr.set_line_width(1.5)
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.45)
            cr.set_dash([3.0, 3.0])
            x = x_for(self._now)
            cr.move_to(x, pad_top)
            cr.line_to(x, pad_top + plot_h)
            cr.stroke()
            cr.set_dash([])

        return False
