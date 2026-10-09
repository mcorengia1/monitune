"""The 24-hour curve of a dynamic profile, drawn and edited in place.

A schedule is hard to read as a list of numbers and obvious as a shape, which
also makes the midnight wrap visible: the line leaves the right edge at the
same height it enters the left one.

The graph is also where the schedule is edited, because dragging a point *is*
the whole interaction. There is no time to type, so there is nothing to parse,
no invalid input to reject and no error to show. And since a point cannot be
dragged past its neighbours, two of them can never land on the same minute:
the duplicate-time case does not exist rather than being handled.
"""

from __future__ import annotations

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GObject, Gtk  # noqa: E402

from ..schedule import (  # noqa: E402
    MINUTE_STEP,
    MINUTES_PER_DAY,
    format_time,
    point_window,
    snap_minute,
    value_at,
)

# Tall enough to place a point with some precision, while the list of points
# below it still fits in the window.
HEIGHT = 170

# One sample every 10 minutes: smooth to the eye, cheap to draw.
SAMPLE_MINUTES = 10

# How far from a point the pointer still counts as being on it, and how big
# the point is drawn.
HIT_RADIUS = 11.0
POINT_RADIUS = 4.0

# The vertical markers: "now" is dashed, the solar ones are dotted, so they
# stay apart at a glance without needing a second colour.
DASHED = [3.0, 3.0]
DOTTED = [1.0, 3.0]

# How far down a label drops when it cannot share a row with its neighbour.
LABEL_ROW = 9.0

# Blank space left between two labels on the same row.
LABEL_GAP = 6.0


def stack_labels(boxes, gap: float = LABEL_GAP) -> list[int]:
    """Puts each label on a row where it does not touch the ones before it.

    `boxes` is (left, width) per label, in drawing order; the result is the row
    each one goes on. Labels are placed left to right and take the first row
    with space, so two markers an hour apart sit side by side and two at nearly
    the same time end up stacked instead of overprinted.
    """
    rows: list[float] = []
    placed = [0] * len(boxes)
    for index in sorted(range(len(boxes)), key=lambda i: boxes[i][0]):
        left, width = boxes[index]
        for row, filled_to in enumerate(rows):
            if left >= filled_to + gap:
                rows[row] = left + width
                placed[index] = row
                break
        else:
            rows.append(left + width)
            placed[index] = len(rows) - 1
    return placed


class Plot:
    """Where the graph sits inside the widget, and how to map both ways.

    Plain arithmetic in a class of its own, so the hit testing the editor
    depends on can be tested without a display.
    """

    PAD_LEFT = 32
    PAD_RIGHT = 12
    PAD_TOP = 14
    PAD_BOTTOM = 20

    def __init__(self, width: int, height: int):
        self.width = width
        self.height = height
        self.plot_w = max(1.0, width - self.PAD_LEFT - self.PAD_RIGHT)
        self.plot_h = max(1.0, height - self.PAD_TOP - self.PAD_BOTTOM)

    def x_for(self, minute: float) -> float:
        return self.PAD_LEFT + self.plot_w * (minute / MINUTES_PER_DAY)

    def y_for(self, value: float) -> float:
        return self.PAD_TOP + self.plot_h * (1.0 - value / 100.0)

    def minute_for(self, x: float) -> int:
        share = (x - self.PAD_LEFT) / self.plot_w
        return max(0, min(MINUTES_PER_DAY - 1, int(round(share * MINUTES_PER_DAY))))

    def value_for(self, y: float) -> int:
        share = 1.0 - (y - self.PAD_TOP) / self.plot_h
        return max(0, min(100, int(round(share * 100))))

    def hit(self, points, x: float, y: float, radius: float = HIT_RADIUS):
        """The index of the point under (x, y), nearest first, or None."""
        best, best_distance = None, radius * radius
        for index, (minute, value) in enumerate(points):
            dx = self.x_for(minute) - x
            dy = self.y_for(value) - y
            distance = dx * dx + dy * dy
            if distance <= best_distance:
                best, best_distance = index, distance
        return best


class CurveView(Gtk.DrawingArea):
    """Draws a schedule as brightness against the time of day, and edits it."""

    __gsignals__ = {
        # The schedule changed and is worth saving: carries the new point list.
        "points-changed": (GObject.SignalFlags.RUN_LAST, None, (object,)),
        # A point is being dragged: index, minute, value. Fires continuously,
        # so a listener should only update what it displays.
        "point-preview": (GObject.SignalFlags.RUN_LAST, None, (int, int, int)),
    }

    def __init__(self):
        super().__init__()
        self._points: list[tuple[int, int]] = []
        self._now: int | None = None
        self._sunrise: int | None = None
        self._sunset: int | None = None
        self._editable = False
        self._drag: int | None = None
        self._hover: int | None = None
        self._selected: int | None = None
        self.set_size_request(-1, HEIGHT)

        self.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
            | Gdk.EventMask.KEY_PRESS_MASK
        )
        self.connect("draw", self._on_draw)
        self.connect("button-press-event", self._on_press)
        self.connect("button-release-event", self._on_release)
        self.connect("motion-notify-event", self._on_motion)
        self.connect("leave-notify-event", self._on_leave)
        self.connect("key-press-event", self._on_key)

    def set_points(self, points) -> None:
        self._points = [(int(m), int(v)) for m, v in (points or [])]
        if self._selected is not None and self._selected >= len(self._points):
            self._selected = None
        self.queue_draw()

    def set_now(self, minute: int | None) -> None:
        self._now = minute
        self.queue_draw()

    def set_solar(self, sunrise: int | None, sunset: int | None) -> None:
        """Marks today's sunrise and sunset on the graph.

        A schedule is drawn against the clock, but what it is usually for is
        the daylight: seeing where the light actually changes is what tells you
        whether a ramp is in the right place. Either may be None at polar
        latitudes, where the sun does not necessarily rise or set.
        """
        self._sunrise, self._sunset = sunrise, sunset
        self.queue_draw()

    def set_editable(self, editable: bool) -> None:
        """Turns the graph from a picture into the editor."""
        self._editable = bool(editable)
        self.set_can_focus(self._editable)
        self.queue_draw()

    # ----------------------------------------------------------------- edits

    def _plot(self) -> Plot:
        return Plot(self.get_allocated_width(), self.get_allocated_height())

    def _commit(self) -> None:
        self.queue_draw()
        self.emit("points-changed", list(self._points))

    def _move(self, index: int, minute: int, value: int) -> None:
        """Puts a point somewhere, without letting it pass its neighbours."""
        low, high = point_window(self._points, index)
        minute = max(low, min(high, minute))
        self._points[index] = (minute, max(0, min(100, value)))

    def _add(self, minute: int, value: int) -> None:
        minute = snap_minute(minute)
        if any(existing == minute for existing, _ in self._points):
            return  # the click was on the grid slot of a point already there
        self._points = sorted(self._points + [(minute, value)])
        self._selected = next(
            index for index, (m, _) in enumerate(self._points) if m == minute
        )
        self._commit()

    def _remove(self, index: int) -> None:
        if len(self._points) <= 1:
            return  # a schedule without points means nothing
        del self._points[index]
        self._hover = self._selected = None
        self._commit()

    # ---------------------------------------------------------------- events

    def _on_press(self, _widget, event) -> bool:
        # Only the first press of a double click: otherwise clicking twice on
        # an empty spot would add two points on top of each other.
        if not self._editable or event.type != Gdk.EventType.BUTTON_PRESS:
            return False
        self.grab_focus()
        plot = self._plot()
        index = plot.hit(self._points, event.x, event.y)

        if event.button == Gdk.BUTTON_SECONDARY:
            if index is not None:
                self._remove(index)
            return True
        if event.button != Gdk.BUTTON_PRIMARY:
            return False

        if index is None:
            self._add(plot.minute_for(event.x), plot.value_for(event.y))
            return True

        self._selected = self._drag = index
        self._set_cursor("grabbing")
        self.queue_draw()
        return True

    def _on_motion(self, _widget, event) -> bool:
        if not self._editable:
            return False
        plot = self._plot()

        if self._drag is None:
            hover = plot.hit(self._points, event.x, event.y)
            if hover != self._hover:
                self._hover = hover
                self._set_cursor("grab" if hover is not None else "crosshair")
                self.queue_draw()
            return False

        self._move(
            self._drag,
            snap_minute(plot.minute_for(event.x)),
            plot.value_for(event.y),
        )
        minute, value = self._points[self._drag]
        self.emit("point-preview", self._drag, minute, value)
        self.queue_draw()
        return True

    def _on_release(self, _widget, _event) -> bool:
        if self._drag is None:
            return False
        self._drag = None
        self._set_cursor("grab" if self._hover is not None else "crosshair")
        self._commit()
        return True

    def _on_leave(self, _widget, _event) -> bool:
        if self._hover is not None and self._drag is None:
            self._hover = None
            self.queue_draw()
        return False

    def _on_key(self, _widget, event) -> bool:
        """Arrow keys nudge the selected point; Delete removes it.

        Without this the graph would be reachable only with a mouse.
        """
        if not self._editable or not self._points:
            return False
        index = min(self._selected or 0, len(self._points) - 1)
        minute, value = self._points[index]

        if event.keyval in (Gdk.KEY_Delete, Gdk.KEY_BackSpace):
            self._remove(index)
            return True
        if event.keyval == Gdk.KEY_Left:
            minute -= MINUTE_STEP
        elif event.keyval == Gdk.KEY_Right:
            minute += MINUTE_STEP
        elif event.keyval == Gdk.KEY_Up:
            value += 1
        elif event.keyval == Gdk.KEY_Down:
            value -= 1
        else:
            return False  # Tab and the rest stay with the focus chain

        self._selected = index
        self._move(index, minute, value)
        self._commit()
        return True

    def _set_cursor(self, name: str) -> None:
        window = self.get_window()
        if window is None:
            return
        window.set_cursor(Gdk.Cursor.new_from_name(window.get_display(), name))

    # ------------------------------------------------------------------ draw

    def _on_draw(self, widget, cr) -> bool:
        plot = Plot(widget.get_allocated_width(), widget.get_allocated_height())

        # Colours come from the GTK theme, so the graph follows a light or dark
        # desktop instead of hardcoding a palette.
        style = widget.get_style_context()
        fg = style.get_color(Gtk.StateFlags.NORMAL)
        accent = style.get_color(Gtk.StateFlags.LINK)

        def ink(alpha: float, colour=None) -> None:
            colour = colour or fg
            cr.set_source_rgba(colour.red, colour.green, colour.blue, alpha)

        # Grid: every three hours, stronger every six, plus 0/50/100%.
        cr.set_line_width(1.0)
        for hour in range(0, 25, 3):
            ink(0.16 if hour % 6 == 0 else 0.07)
            x = plot.x_for(hour * 60)
            cr.move_to(x, plot.PAD_TOP)
            cr.line_to(x, plot.PAD_TOP + plot.plot_h)
            cr.stroke()
        ink(0.12)
        for value in (0, 50, 100):
            y = plot.y_for(value)
            cr.move_to(plot.PAD_LEFT, y)
            cr.line_to(plot.PAD_LEFT + plot.plot_w, y)
        cr.stroke()

        ink(0.55)
        cr.set_font_size(9)
        for value in (0, 50, 100):
            cr.move_to(4, plot.y_for(value) + 3)
            cr.show_text(f"{value}%")
        for hour in (0, 6, 12, 18):
            cr.move_to(plot.x_for(hour * 60) + 2, plot.height - 6)
            cr.show_text(f"{hour:02d}")

        if not self._points:
            self._draw_markers(cr, plot, fg)
            ink(0.5)
            cr.move_to(plot.PAD_LEFT + 8, plot.PAD_TOP + plot.plot_h / 2)
            cr.show_text(
                "Click to place the first point" if self._editable
                else "No points yet"
            )
            return False

        # The curve, sampled through the day, with the area under it filled so
        # "brighter" reads as "more".
        samples = [
            (
                plot.x_for(minute),
                plot.y_for(value_at(self._points, min(minute, MINUTES_PER_DAY - 1))),
            )
            for minute in range(0, MINUTES_PER_DAY + 1, SAMPLE_MINUTES)
        ]

        cr.move_to(samples[0][0], plot.PAD_TOP + plot.plot_h)
        for point in samples:
            cr.line_to(*point)
        cr.line_to(samples[-1][0], plot.PAD_TOP + plot.plot_h)
        cr.close_path()
        ink(0.08, accent)
        cr.fill()

        cr.set_line_width(2.0)
        ink(0.85, accent)
        cr.move_to(*samples[0])
        for point in samples[1:]:
            cr.line_to(*point)
        cr.stroke()

        # Sunrise, sunset and now, behind the points so they never hide one.
        self._draw_markers(cr, plot, fg)

        # The points the user actually set. The active one gets a ring, so it
        # is clear which one the arrow keys will move.
        for index, (minute, value) in enumerate(self._points):
            x, y = plot.x_for(minute), plot.y_for(value)
            active = index in (self._hover, self._drag)
            radius = POINT_RADIUS + (1.5 if active else 0.0)

            ink(1.0, accent)
            cr.arc(x, y, radius, 0, 6.2832)
            cr.fill()
            if index == self._selected:
                cr.set_line_width(1.5)
                ink(0.6, accent)
                cr.arc(x, y, radius + 3.0, 0, 6.2832)
                cr.stroke()

        # While a point is under the pointer or being dragged, say what it is:
        # the exact numbers are what the graph alone cannot show.
        active = self._drag if self._drag is not None else self._hover
        if active is not None:
            self._draw_readout(cr, plot, fg, self._points[active])

        return False

    def _draw_markers(self, cr, plot: Plot, fg) -> None:
        """The vertical lines: sunrise, sunset and the current time."""
        markers = [
            (self._sunrise, "sunrise", DOTTED, 0.30),
            (self._sunset, "sunset", DOTTED, 0.30),
            (self._now, "now", DASHED, 0.45),
        ]
        markers = [m for m in markers if m[0] is not None]
        if not markers:
            return

        cr.set_font_size(8)
        cr.set_line_width(1.0)
        for minute, _, dash, alpha in markers:
            cr.set_source_rgba(fg.red, fg.green, fg.blue, alpha)
            cr.set_dash(dash)
            x = plot.x_for(minute)
            cr.move_to(x, plot.PAD_TOP)
            cr.line_to(x, plot.PAD_TOP + plot.plot_h)
            cr.stroke()
        cr.set_dash([])

        # Each line is named, and names that would run into each other are put
        # on separate rows rather than drawn on top of one another.
        boxes = []
        for minute, text, _, _ in markers:
            width = cr.text_extents(text).width
            left = plot.x_for(minute) - width / 2
            left = max(plot.PAD_LEFT, min(plot.width - plot.PAD_RIGHT - width, left))
            boxes.append((left, width))

        for (left, _), (_, text, _, alpha), row in zip(
            boxes, markers, stack_labels(boxes)
        ):
            cr.set_source_rgba(fg.red, fg.green, fg.blue, alpha + 0.15)
            cr.move_to(left, plot.PAD_TOP - 4 + row * LABEL_ROW)
            cr.show_text(text)

    @staticmethod
    def _draw_readout(cr, plot: Plot, fg, point) -> None:
        minute, value = point
        text = f"{format_time(minute)} · {value}%"
        cr.set_font_size(10)
        extents = cr.text_extents(text)
        box_w, box_h = extents.width + 10, 16.0

        # Flipped to the other side of the point near the right edge, so the
        # label never falls outside the widget.
        x = plot.x_for(minute) + 10
        if x + box_w > plot.width:
            x = plot.x_for(minute) - box_w - 10
        y = max(plot.PAD_TOP, plot.y_for(value) - box_h - 8)

        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.82)
        cr.rectangle(x, y, box_w, box_h)
        cr.fill()
        # The inverse of the foreground, so the text reads on the dark box in a
        # light theme and on the light box in a dark one.
        cr.set_source_rgba(1.0 - fg.red, 1.0 - fg.green, 1.0 - fg.blue, 0.95)
        cr.move_to(x + 5, y + box_h - 5)
        cr.show_text(text)
