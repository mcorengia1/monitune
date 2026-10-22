"""Management panel: profiles, automatic mode, revert policy and location.

Unlike the popup panel, this is a normal decorated window: it does not hide on
focus loss, because values get typed and dropdowns get used here.
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk, Pango  # noqa: E402

from ..color import K_STEP, NEUTRAL_K, WARMEST_K, quantize  # noqa: E402
from ..config import (  # noqa: E402
    PROFILE_DYNAMIC,
    PROFILE_STATIC,
    REVERT_NEVER,
    REVERT_NEXT_TRANSITION,
)
from ..engine import ALL  # noqa: E402
from ..schedule import MINUTE_STEP, minute_of_day, point_window  # noqa: E402
from .curveview import CurveView  # noqa: E402
from .style import install_css  # noqa: E402

# Same wording as the panel: they answer "how long does a change last?".
REVERT_OPTIONS = [
    (REVERT_NEXT_TRANSITION, "Until the next sunrise or sunset"),
    (REVERT_NEVER, "Until I change it"),
]

# "Fixed" and "Scheduled" rather than "static" and "dynamic": the question is
# what the profile does, not what the config file calls it.
KIND_OPTIONS = [
    (PROFILE_STATIC, "Fixed brightness"),
    (PROFILE_DYNAMIC, "Scheduled"),
]

KIND_HINT = (
    "A fixed profile is a single brightness, applied as-is.\n\nA scheduled "
    "profile follows the times you set: the brightness ramps smoothly from one "
    "point to the next, and the last point of the day runs into the first one "
    "across midnight.\n\nWhile a monitor is on a scheduled profile it keeps "
    "following that schedule, instead of returning to automatic at the next "
    "sunrise."
)

# A burst of clicks on a spin button should reach the monitors once, when it
# stops. Every DDC write costs about 0.4 seconds per monitor, so applying each
# value on the way would leave the brightness stepping through them for
# seconds after the user let go.
REAPPLY_DELAY_MS = 400

# How often the automatic values are recomputed, in minutes.
POLL_CHOICES = [5, 10, 15, 30]

POLL_HINT = (
    "How often Monitune recomputes the brightness and colour temperature in "
    "automatic mode and scheduled profiles. A new value is only written when it "
    "changed, so outside sunrise and sunset nothing happens. Shorter intervals "
    "make the transitions smoother; longer ones touch the monitors less."
)

REVERT_HINT = (
    "What happens by default when you pin a profile or a manual brightness on "
    "this monitor. It can be overridden per adjustment from the panel."
)


WARMTH_HINT = (
    "Warms the picture by lowering the monitor's own blue and green gains, "
    "following daylight: the day temperature by day, the night one at night.\n\n"
    "This takes over the monitor's \"User\" colour preset. Its original preset "
    "comes back whenever the temperature returns to neutral (6500 K)."
)

UNSUPPORTED_HINT = (
    "This monitor does not expose its colour preset and RGB gains over DDC/CI, "
    "so its colour temperature cannot be changed."
)

RECALIBRATE_HINT = (
    "Use this after changing colours from the monitor's own menu. Monitune puts "
    "back the colours it found, forgets them and reads them again the next time "
    "it warms the screen. It also checks again whether the monitor supports it."
)


def _labeled(text: str, widget: Gtk.Widget) -> Gtk.Box:
    """Row with a label on the left and a control on the right."""
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    label = Gtk.Label(label=text, xalign=0)
    label.set_hexpand(True)
    row.pack_start(label, True, True, 0)
    row.pack_end(widget, False, False, 0)
    return row


def _section(text: str) -> Gtk.Label:
    label = Gtk.Label(xalign=0)
    label.set_markup(f"<b>{GLib_escape(text)}</b>")
    label.set_margin_top(6)
    return label


def GLib_escape(text: str) -> str:
    from gi.repository import GLib

    return GLib.markup_escape_text(text)


class SettingsWindow(Gtk.Window):
    """Preferences window. Changes are saved immediately."""

    def __init__(self, controller):
        super().__init__(title="Monitune Preferences")
        self.controller = controller
        install_css()
        self.set_default_size(720, 620)
        self.set_border_width(0)
        self.connect("delete-event", self._on_close)

        # Which profile the editor on the right is showing. Kept across
        # rebuilds, so saving a point does not send the user back to the top.
        self._selected_profile: str | None = None
        self._list_names: list[str] = []
        self._refresh_pending = False
        self._detail_pending = False
        self._curves: dict[str, CurveView] = {}
        # The live widgets of the schedule being edited, in point order.
        self._point_rows: list[tuple[Gtk.SpinButton, ...]] = []
        # Set while the editor is being filled from saved data, so writing a
        # value into a spin button does not read as the user changing it.
        self._syncing = False
        # The pending trip to the monitors, if a change is waiting to settle.
        self._reapply_timer = 0

        self._notebook = Gtk.Notebook()
        self._notebook.set_border_width(10)
        self.add(self._notebook)

        self._monitors_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._profiles_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._general_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        for page, title in (
            (self._monitors_page, "Monitors"),
            (self._profiles_page, "Profiles"),
            (self._general_page, "General"),
        ):
            scroller = Gtk.ScrolledWindow()
            scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            container.set_border_width(12)
            # Expanding: the profiles page splits into two columns that have to
            # fill the tab. The other pages stack fixed-height rows, so for
            # them this only leaves empty space at the bottom.
            container.pack_start(page, True, True, 0)
            scroller.add(container)
            self._notebook.append_page(scroller, Gtk.Label(label=title))

    # --------------------------------------------------------------- refresh

    def refresh(self) -> None:
        """Rebuilds the three tabs from the current configuration."""
        self._build_monitors()
        self._build_profiles()
        self._build_general()
        self.show_all()

    def _refresh_soon(self) -> None:
        """Rebuilds once the signal being handled has finished emitting.

        Rebuilding inline destroys the very widget whose handler is running:
        the combo still unwinding its popup, the button still inside its own
        click. GTK then goes on to touch an object that no longer exists, which
        at best logs "assertion 'G_IS_OBJECT (object)' failed" and at worst
        takes the whole process down — which is exactly what happened when
        switching a profile to Scheduled.
        """
        if self._refresh_pending:
            return
        self._refresh_pending = True
        GLib.idle_add(self._on_refresh_idle)

    def _on_refresh_idle(self) -> bool:
        self._refresh_pending = False
        self.refresh()
        return False  # do not repeat

    def _reapply_soon(self) -> None:
        """Puts off the trip to the monitors until the changes stop coming.

        The configuration is already saved by the time this is called, so
        nothing is lost if the window closes first — only the hardware write
        waits. Without it, holding down a spin button queued one round of DDC
        writes per step, and the window had to sit through every one.
        """
        if self._reapply_timer:
            GLib.source_remove(self._reapply_timer)
        self._reapply_timer = GLib.timeout_add(REAPPLY_DELAY_MS, self._on_reapply_due)

    def _on_reapply_due(self) -> bool:
        self._reapply_timer = 0
        self.controller.reapply()
        return False  # do not repeat

    def _flush_reapply(self) -> None:
        """Applies what is waiting now, rather than after the delay."""
        if self._reapply_timer:
            GLib.source_remove(self._reapply_timer)
            self._reapply_timer = 0
            self.controller.reapply()

    @staticmethod
    def _clear(box: Gtk.Box) -> None:
        for child in box.get_children():
            box.remove(child)

    # -------------------------------------------------------------- monitors

    def _build_monitors(self) -> None:
        self._clear(self._monitors_page)
        config = self.controller.config
        status = self.controller.status_snapshot()
        monitors = status.get("monitors", [])

        if not monitors:
            self._monitors_page.pack_start(
                Gtk.Label(label="No monitors detected."), False, False, 0
            )
            return

        for monitor in monitors:
            key = monitor["key"]
            entry = config.monitor(key)

            self._monitors_page.pack_start(_section(monitor["label"]), False, False, 0)
            hint = Gtk.Label(label=key, xalign=0)
            hint.get_style_context().add_class("monitune-status")
            self._monitors_page.pack_start(hint, False, False, 0)

            # This monitor's own revert policy
            combo = Gtk.ComboBoxText()
            for _, text in REVERT_OPTIONS:
                combo.append_text(text)
            current = entry.get("revert") or config.default_revert
            combo.set_active(
                next((i for i, (k, _) in enumerate(REVERT_OPTIONS) if k == current), 0)
            )
            combo.connect("changed", self._on_revert_changed, key)
            combo.set_tooltip_text(REVERT_HINT)
            self._monitors_page.pack_start(
                _labeled("A manual change lasts", combo), False, False, 0
            )

            low, high = config.auto_range(key)
            min_spin = Gtk.SpinButton.new_with_range(0, 100, 1)
            min_spin.set_value(low)
            min_spin.connect("value-changed", self._on_auto_changed, key, "min")
            self._monitors_page.pack_start(
                _labeled("Automatic mode · minimum brightness (night)", min_spin),
                False, False, 0,
            )

            max_spin = Gtk.SpinButton.new_with_range(0, 100, 1)
            max_spin.set_value(high)
            max_spin.connect("value-changed", self._on_auto_changed, key, "max")
            self._monitors_page.pack_start(
                _labeled("Automatic mode · maximum brightness (day)", max_spin),
                False, False, 0,
            )

            self._temperature_rows(key, monitor.get("temp_supported", False))

            self._monitors_page.pack_start(
                Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 6
            )

    def _temperature_rows(self, key: str, supported: bool) -> None:
        """Warming on or off, its day and night temperatures, and recalibration."""
        enabled, day, night = self.controller.config.temperature_settings(key)

        switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        switch.set_active(enabled and supported)
        switch.set_sensitive(supported)
        switch.set_tooltip_text(WARMTH_HINT if supported else UNSUPPORTED_HINT)
        self._monitors_page.pack_start(
            _labeled("Warm the screen at night", switch), False, False, 0
        )

        spins = []
        for field, text, value in (
            ("day", "Color temperature · day (K)", day),
            ("night", "Color temperature · night (K)", night),
        ):
            spin = Gtk.SpinButton.new_with_range(WARMEST_K, NEUTRAL_K, K_STEP)
            spin.set_value(value)
            spin.set_sensitive(enabled and supported)
            spin.connect("value-changed", self._on_temperature_changed, key, field)
            self._monitors_page.pack_start(_labeled(text, spin), False, False, 0)
            spins.append(spin)
        switch.connect("notify::active", self._on_temperature_toggled, key, spins)

        reset = Gtk.Button(label="Reset color calibration")
        reset.set_tooltip_text(RECALIBRATE_HINT)
        reset.connect("clicked", lambda *_: self.controller.reset_color_calibration(key))
        self._monitors_page.pack_start(_labeled("", reset), False, False, 0)

    def _set_temperature(self, key: str, field: str, value) -> None:
        config = self.controller.config
        entry = config.monitor(key)
        temperature = dict(entry.get("temperature") or config["defaults"]["temperature"])
        temperature[field] = value
        entry["temperature"] = temperature
        self.controller.save_config()
        self._reapply_soon()

    def _on_temperature_toggled(self, switch, _param, key: str, spins) -> None:
        active = switch.get_active()
        for spin in spins:
            spin.set_sensitive(active)
        self._set_temperature(key, "enabled", active)

    def _on_temperature_changed(self, spin, key: str, field: str) -> None:
        self._set_temperature(key, field, quantize(spin.get_value()))

    def _on_revert_changed(self, combo, key: str) -> None:
        index = combo.get_active()
        if 0 <= index < len(REVERT_OPTIONS):
            self.controller.config.monitor(key)["revert"] = REVERT_OPTIONS[index][0]
            self.controller.save_config()

    def _on_auto_changed(self, spin, key: str, field: str) -> None:
        entry = self.controller.config.monitor(key)
        auto = entry.get("auto") or dict(self.controller.config["defaults"]["auto"])
        auto[field] = int(spin.get_value())
        entry["auto"] = auto
        self.controller.save_config()
        self._reapply_soon()

    # -------------------------------------------------------------- profiles

    def _build_profiles(self) -> None:
        """The profiles, as a list on the left and one editor on the right.

        One editor at a time, rather than every profile's editor stacked in a
        column: it keeps the page short however many profiles there are, and it
        is what leaves the graph enough room to be dragged on.
        """
        self._clear(self._profiles_page)
        self._curves = {}
        self._point_rows = []

        names = list(self.controller.config.profiles)
        if self._selected_profile not in names:
            self._selected_profile = names[0] if names else None

        split = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        split.pack_start(self._profile_list(names), False, False, 0)

        self._detail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        split.pack_start(self._detail, True, True, 0)

        self._profiles_page.pack_start(split, True, True, 0)
        self._build_detail()

    def _profile_list(self, names: list[str]) -> Gtk.Widget:
        """The column of profile names, with the current value under each."""
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        column.set_size_request(160, -1)

        listbox = Gtk.ListBox()
        listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        selected_row = None
        for name in names:
            row = Gtk.ListBoxRow()
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            box.set_border_width(6)
            label = Gtk.Label(label=name, xalign=0)
            label.set_ellipsize(Pango.EllipsizeMode.END)
            box.pack_start(label, False, False, 0)
            detail = Gtk.Label(label=self._list_subtitle(name), xalign=0)
            detail.get_style_context().add_class("monitune-status")
            box.pack_start(detail, False, False, 0)
            row.add(box)
            listbox.add(row)
            if name == self._selected_profile:
                selected_row = row

        # Selected before the handler is connected, so restoring the selection
        # after a rebuild does not look like the user clicking.
        if selected_row is not None:
            listbox.select_row(selected_row)
        listbox.connect("row-selected", self._on_profile_selected)
        self._list_names = names

        frame = Gtk.Frame()
        frame.add(listbox)
        column.pack_start(frame, True, True, 0)

        add = Gtk.Button(label="Add profile")
        add.connect("clicked", self._on_add_profile)
        column.pack_start(add, False, False, 0)
        return column

    def _list_subtitle(self, name: str) -> str:
        config = self.controller.config
        value = config.profile_value(name, self._now())
        if config.profile_kind(name) == PROFILE_DYNAMIC:
            return f"{value}% · scheduled"
        return f"{value}%"

    def _on_profile_selected(self, listbox, row) -> None:
        if row is None:
            return
        index = row.get_index()
        if not 0 <= index < len(self._list_names):
            return
        name = self._list_names[index]
        if name == self._selected_profile:
            return
        self._selected_profile = name
        self._build_detail_soon()

    # ---------------------------------------------------------------- detail

    def _build_detail(self) -> None:
        """The editor for the selected profile."""
        self._clear(self._detail)
        self._curves = {}
        self._point_rows = []
        name = self._selected_profile
        if name is None:
            self._detail.pack_start(
                Gtk.Label(label="No profiles yet."), False, False, 0
            )
            self._detail.show_all()
            return

        config = self.controller.config
        kind = config.profile_kind(name)

        name_entry = Gtk.Entry()
        name_entry.set_text(name)
        name_entry.connect("activate", self._on_rename, name)
        name_entry.connect("focus-out-event", self._on_rename_focus, name)
        self._detail.pack_start(_labeled("Name", name_entry), False, False, 0)

        kind_combo = Gtk.ComboBoxText()
        for _, text in KIND_OPTIONS:
            kind_combo.append_text(text)
        kind_combo.set_active(
            next((i for i, (k, _) in enumerate(KIND_OPTIONS) if k == kind), 0)
        )
        kind_combo.set_tooltip_text(KIND_HINT)
        kind_combo.connect("changed", self._on_kind_changed, name)
        self._detail.pack_start(_labeled("Kind", kind_combo), False, False, 0)

        if kind == PROFILE_DYNAMIC:
            self._detail.pack_start(self._schedule_editor(name), False, False, 0)
        else:
            spin = Gtk.SpinButton.new_with_range(0, 100, 1)
            spin.set_value(config.profile_value(name, self._now()) or 0)
            spin.connect("value-changed", self._on_profile_value, name)
            self._detail.pack_start(_labeled("Brightness", spin), False, False, 0)

        delete = Gtk.Button(label=f"Delete “{name}”")
        delete.connect("clicked", self._on_delete_profile, name)
        self._detail.pack_end(delete, False, False, 0)
        self._detail.show_all()

    def _build_detail_soon(self) -> None:
        """Rebuilds the editor once the signal being handled has finished.

        Same hazard as `_refresh_soon`, narrower blast radius: this leaves the
        profile list alone, so it is safe to call from a list row's own handler.
        """
        if self._detail_pending:
            return
        self._detail_pending = True
        GLib.idle_add(self._on_detail_idle)

    def _on_detail_idle(self) -> bool:
        self._detail_pending = False
        self._build_detail()
        return False  # do not repeat

    def _schedule_editor(self, name: str) -> Gtk.Widget:
        """The editable graph, with one row per point underneath it."""
        points = self.controller.config.profile_points(name)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        curve = CurveView()
        curve.set_editable(True)
        curve.set_points(points)
        curve.set_now(minute_of_day(self._now()))
        curve.set_solar(*self.controller.engine.solar_minutes())
        curve.connect("points-changed", self._on_curve_changed, name)
        curve.connect("point-preview", self._on_curve_preview)
        self._curves[name] = curve
        box.pack_start(curve, False, False, 0)

        hint = Gtk.Label(
            label=(
                "Drag a point to move it. Click an empty spot to add one, "
                "right-click a point to remove it. The arrow keys nudge the "
                "selected point."
            ),
            xalign=0,
        )
        hint.set_line_wrap(True)
        hint.get_style_context().add_class("monitune-status")
        box.pack_start(hint, False, False, 0)

        self._rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.pack_start(self._rows_box, False, False, 0)
        self._fill_point_rows(name, points)

        add = Gtk.Button(label="Add point")
        add.connect("clicked", self._on_add_point, name)
        box.pack_start(add, False, False, 4)
        return box

    def _fill_point_rows(self, name: str, points) -> None:
        self._clear(self._rows_box)
        self._point_rows = []
        for index in range(len(points)):
            self._rows_box.pack_start(
                self._point_row(name, index, points), False, False, 0
            )

    def _point_row(self, name: str, index: int, points) -> Gtk.Box:
        """One point, for setting an exact time and brightness by keyboard.

        The hour and the minute are separate spin buttons rather than one
        "HH:MM" field, so what gets typed is always just a number: there is no
        format to get wrong, nothing to parse and no invalid time to reject.
        Odd minutes are easier to reach by dragging the point anyway.
        """
        minute, value = points[index]
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)

        hour_spin = Gtk.SpinButton.new_with_range(0, 23, 1)
        hour_spin.set_width_chars(2)
        hour_spin.set_value(minute // 60)
        hour_spin.connect("value-changed", self._on_point_changed, name, index)
        row.pack_start(hour_spin, False, False, 0)

        row.pack_start(Gtk.Label(label=":"), False, False, 0)

        minute_spin = Gtk.SpinButton.new_with_range(0, 59, MINUTE_STEP)
        minute_spin.set_width_chars(2)
        minute_spin.set_value(minute % 60)
        minute_spin.connect("value-changed", self._on_point_changed, name, index)
        row.pack_start(minute_spin, False, False, 8)

        value_spin = Gtk.SpinButton.new_with_range(0, 100, 1)
        value_spin.set_width_chars(3)
        value_spin.set_value(value)
        value_spin.connect("value-changed", self._on_point_changed, name, index)
        row.pack_start(value_spin, False, False, 0)

        percent = Gtk.Label(label="%", xalign=0)
        percent.get_style_context().add_class("monitune-status")
        percent.set_hexpand(True)
        row.pack_start(percent, True, True, 0)

        delete = Gtk.Button.new_from_icon_name(
            "list-remove-symbolic", Gtk.IconSize.BUTTON
        )
        delete.set_tooltip_text("Remove this point")
        delete.connect("clicked", self._on_delete_point, name, index)
        row.pack_start(delete, False, False, 0)

        self._point_rows.append((hour_spin, minute_spin, value_spin))
        return row

    # ------------------------------------------------------- schedule edits

    def _now(self):
        return self.controller.engine.now()

    def _commit_rows(self, name: str, index: int) -> None:
        """The rows are the schedule: read all of them, in order, and save.

        Reading every row instead of patching the one that changed is what
        makes this hard to confuse. The row that did change is then held inside
        the gap between its neighbours, so points keep their order: a row keeps
        its position for as long as it exists, there is no stale identity to
        guard against, and two points can never land on the same minute.
        """
        points = [
            (
                int(hour.get_value()) * 60 + int(minute.get_value()),
                int(value.get_value()),
            )
            for hour, minute, value in self._point_rows
        ]
        stored = self.controller.config.profile_points(name)
        if 0 <= index < len(points) == len(stored):
            low, high = point_window(stored, index)
            at, value = points[index]
            points[index] = (max(low, min(high, at)), value)
        self._store_points(name, points)

    def _store_points(self, name: str, points, rebuild: bool = False) -> None:
        """Saves a schedule and pushes it everywhere it is shown."""
        config = self.controller.config
        with config.lock:
            config.set_profile_points(name, points)
            self.controller.save_config()
        self._reapply_soon()

        stored = config.profile_points(name)
        if rebuild or len(stored) != len(self._point_rows):
            # A point appeared or went away, so the rows have to be rebuilt —
            # deferred, because this may be running inside the graph's own
            # handler.
            self._build_detail_soon()
        else:
            self._sync_editor(name, stored)
        self.controller.refresh_ui()

    def _sync_editor(self, name: str, points) -> None:
        """Pushes saved points back into the graph and the rows, in place.

        Updating the widgets rather than rebuilding them is what lets the arrow
        keys and a spin button's own arrows repeat: a rebuild would take the
        focus away after the first press.
        """
        self._syncing = True
        try:
            curve = self._curves.get(name)
            if curve is not None:
                curve.set_points(points)
            for index, (hour, minute, value) in enumerate(self._point_rows):
                hour.set_value(points[index][0] // 60)
                minute.set_value(points[index][0] % 60)
                value.set_value(points[index][1])
        finally:
            self._syncing = False

    def _on_point_changed(self, _spin, name: str, index: int) -> None:
        if self._syncing:
            return
        self._commit_rows(name, index)

    def _on_curve_changed(self, _curve, points, name: str) -> None:
        self._store_points(name, points)

    def _on_curve_preview(self, _curve, index: int, minute: int, value: int) -> None:
        """Keeps the rows in step with a point being dragged, without saving."""
        if not 0 <= index < len(self._point_rows):
            return
        self._syncing = True
        try:
            hour_spin, minute_spin, value_spin = self._point_rows[index]
            hour_spin.set_value(minute // 60)
            minute_spin.set_value(minute % 60)
            value_spin.set_value(value)
        finally:
            self._syncing = False

    def _on_delete_point(self, _button, name: str, index: int) -> None:
        points = list(self.controller.config.profile_points(name))
        if len(points) <= 1:
            self._warn(
                "A schedule needs at least one point. Switch the profile to "
                "fixed instead."
            )
            return
        if 0 <= index < len(points):
            del points[index]
            self._store_points(name, points, rebuild=True)

    def _on_add_point(self, _button, name: str) -> None:
        """Adds a point at the first free hour, keeping the current shape."""
        config = self.controller.config
        points = dict(config.profile_points(name))
        for hour in range(24):
            candidate = hour * 60
            if candidate not in points:
                points[candidate] = config.profile_value(name, self._now()) or 50
                self._store_points(name, sorted(points.items()), rebuild=True)
                return
        self._warn("There is already a point for every hour of the day.")

    def _on_kind_changed(self, combo, name: str) -> None:
        """Switches a profile between fixed and scheduled, without losing it."""
        index = combo.get_active()
        if not 0 <= index < len(KIND_OPTIONS):
            return
        wanted = KIND_OPTIONS[index][0]
        config = self.controller.config
        if wanted == config.profile_kind(name):
            return

        # Either way the brightness it means right now is carried over, so
        # switching back and forth changes nothing on the monitor.
        current = config.profile_value(name, self._now()) or 50
        with config.lock:
            if wanted == PROFILE_DYNAMIC:
                config.set_profile_points(name, [(0, current), (12 * 60, current)])
            else:
                config.set_profile_static(name, current)
            self.controller.save_config()
        self._reapply_soon()
        self._refresh_soon()
        self.controller.refresh_ui()

    def _on_rename_focus(self, entry, _event, old_name: str) -> bool:
        self._on_rename(entry, old_name)
        return False

    def _on_rename(self, entry, old_name: str) -> None:
        new_name = entry.get_text().strip()
        profiles = self.controller.config.profiles
        if not new_name or new_name == old_name:
            return
        if new_name in profiles:
            self._warn(f"A profile named \"{new_name}\" already exists.")
            entry.set_text(old_name)
            return
        if old_name not in profiles:
            return

        # Order is preserved by rebuilding the dictionary.
        renamed = {
            (new_name if key == old_name else key): value
            for key, value in profiles.items()
        }
        with self.controller.config.lock:
            self.controller.config["profiles"] = renamed
            # Monitors using the old profile must follow it to its new name.
            for monitor in self.controller.config.monitors.values():
                if monitor.get("profile") == old_name:
                    monitor["profile"] = new_name
            self.controller.save_config()
        # The editor follows the profile to its new name.
        if self._selected_profile == old_name:
            self._selected_profile = new_name
        self._refresh_soon()
        self.controller.refresh_ui()

    def _on_profile_value(self, spin, name: str) -> None:
        config = self.controller.config
        with config.lock:
            config.set_profile_static(name, int(spin.get_value()))
            self.controller.save_config()
        self._reapply_soon()
        self.controller.refresh_ui()

    def _on_delete_profile(self, _button, name: str) -> None:
        profiles = self.controller.config.profiles
        if len(profiles) <= 1:
            self._warn("At least one profile has to remain.")
            return

        # Warn if any monitor is using it right now.
        in_use = [
            entry.get("label") or key
            for key, entry in self.controller.config.monitors.items()
            if entry.get("profile") == name and entry.get("mode") == "profile"
        ]
        message = f"Delete the \"{name}\" profile?"
        if in_use:
            message += "\n\nIn use by: " + ", ".join(in_use)
            message += "\nThose monitors will return to automatic mode."

        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.OK_CANCEL,
            text=message,
        )
        response = dialog.run()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return

        with self.controller.config.lock:
            profiles.pop(name, None)
            for entry in self.controller.config.monitors.values():
                if entry.get("profile") == name:
                    entry["profile"] = None
                    if entry.get("mode") == "profile":
                        entry["mode"] = "auto"
            self.controller.save_config()
        if self._selected_profile == name:
            self._selected_profile = None
        self._refresh_soon()
        self._reapply_soon()
        self.controller.refresh_ui()

    def _on_add_profile(self, _button) -> None:
        profiles = self.controller.config.profiles
        base, index = "New", 1
        name = base
        while name in profiles:
            index += 1
            name = f"{base} {index}"
        with self.controller.config.lock:
            self.controller.config.set_profile_static(name, 50)
            self.controller.save_config()
        self._selected_profile = name
        self._refresh_soon()
        self.controller.refresh_ui()

    def _warn(self, message: str) -> None:
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.OK,
            text=message,
        )
        dialog.run()
        dialog.destroy()

    # --------------------------------------------------------------- general

    def _build_general(self) -> None:
        self._clear(self._general_page)
        config = self.controller.config

        self._general_page.pack_start(_section("Automatic mode"), False, False, 0)

        default_combo = Gtk.ComboBoxText()
        for _, text in REVERT_OPTIONS:
            default_combo.append_text(text)
        default_combo.set_active(
            next(
                (i for i, (k, _) in enumerate(REVERT_OPTIONS) if k == config.default_revert),
                0,
            )
        )
        default_combo.connect("changed", self._on_default_revert)
        default_combo.set_tooltip_text(REVERT_HINT)
        self._general_page.pack_start(
            _labeled("By default, a manual change lasts", default_combo),
            False, False, 0,
        )

        transition = Gtk.SpinButton.new_with_range(1, 240, 5)
        transition.set_value(int(config["transition_minutes"]))
        transition.connect("value-changed", self._on_transition)
        self._general_page.pack_start(
            _labeled("Transition: minutes on each side of the event", transition),
            False, False, 0,
        )

        poll_minutes = max(1, int(config["poll_seconds"]) // 60)
        choices = sorted(set(POLL_CHOICES) | {poll_minutes})
        poll_combo = Gtk.ComboBoxText()
        for minutes in choices:
            poll_combo.append_text(f"Every {minutes} minutes")
        poll_combo.set_active(choices.index(poll_minutes))
        poll_combo.set_tooltip_text(POLL_HINT)
        poll_combo.connect("changed", self._on_poll, choices)
        self._general_page.pack_start(
            _labeled("Update brightness and temperature", poll_combo), False, False, 0
        )

        self._general_page.pack_start(_section("Location"), False, False, 0)
        hint = Gtk.Label(
            label="Detected automatically from the system timezone.", xalign=0
        )
        hint.get_style_context().add_class("monitune-status")
        self._general_page.pack_start(hint, False, False, 0)

        lat = Gtk.SpinButton.new_with_range(-90, 90, 0.1)
        lat.set_digits(4)
        lat.set_value(float(config["location"]["lat"]))
        lat.connect("value-changed", self._on_location, "lat")
        self._general_page.pack_start(_labeled("Latitude", lat), False, False, 0)

        lon = Gtk.SpinButton.new_with_range(-180, 180, 0.1)
        lon.set_digits(4)
        lon.set_value(float(config["location"]["lon"]))
        lon.connect("value-changed", self._on_location, "lon")
        self._general_page.pack_start(_labeled("Longitude", lon), False, False, 0)

        tz_entry = Gtk.Entry()
        tz_entry.set_text(str(config["location"]["tz"]))
        tz_entry.connect("activate", self._on_tz)
        tz_entry.connect("focus-out-event", lambda e, _ev: (self._on_tz(e), False)[1])
        self._general_page.pack_start(_labeled("Timezone", tz_entry), False, False, 0)

        status = self.controller.status_snapshot()
        next_event = status.get("next_event")
        if next_event:
            info = Gtk.Label(label=f"Next solar transition: {next_event}", xalign=0)
            info.get_style_context().add_class("monitune-status")
            self._general_page.pack_start(info, False, False, 0)

        self._general_page.pack_start(_section("Tray icon"), False, False, 0)

        step = Gtk.SpinButton.new_with_range(1, 25, 1)
        step.set_value(int(config["tray"]["scroll_step"]))
        step.connect("value-changed", self._on_scroll_step)
        self._general_page.pack_start(
            _labeled("Brightness change per scroll (%)", step), False, False, 0
        )

        target_combo = Gtk.ComboBoxText()
        targets = [(ALL, "All monitors")]
        targets += [(m["key"], m["label"]) for m in status.get("monitors", [])]
        for _, text in targets:
            target_combo.append_text(text)
        current_target = config["tray"].get("scroll_target", ALL)
        target_combo.set_active(
            next((i for i, (k, _) in enumerate(targets) if k == current_target), 0)
        )
        target_combo.connect("changed", self._on_scroll_target, targets)
        self._general_page.pack_start(
            _labeled("Scrolling affects", target_combo), False, False, 0
        )

    def _on_default_revert(self, combo) -> None:
        index = combo.get_active()
        if 0 <= index < len(REVERT_OPTIONS):
            self.controller.config["defaults"]["revert"] = REVERT_OPTIONS[index][0]
            self.controller.save_config()

    def _on_transition(self, spin) -> None:
        self.controller.config["transition_minutes"] = int(spin.get_value())
        self.controller.save_config()
        self._reapply_soon()

    def _on_poll(self, combo, choices) -> None:
        index = combo.get_active()
        if 0 <= index < len(choices):
            self.controller.config["poll_seconds"] = choices[index] * 60
            self.controller.save_config()

    def _on_location(self, spin, field: str) -> None:
        self.controller.config["location"][field] = round(spin.get_value(), 4)
        self.controller.save_config()
        self._reapply_soon()

    def _on_tz(self, entry) -> None:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        name = entry.get_text().strip()
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            self._warn(f"Unknown timezone: \"{name}\"")
            entry.set_text(str(self.controller.config["location"]["tz"]))
            return
        self.controller.config["location"]["tz"] = name
        self.controller.save_config()
        self._reapply_soon()

    def _on_scroll_step(self, spin) -> None:
        self.controller.config["tray"]["scroll_step"] = int(spin.get_value())
        self.controller.save_config()

    def _on_scroll_target(self, combo, targets) -> None:
        index = combo.get_active()
        if 0 <= index < len(targets):
            self.controller.config["tray"]["scroll_target"] = targets[index][0]
            self.controller.save_config()

    def _on_close(self, *_args) -> bool:
        self._flush_reapply()  # do not make the last edit wait for the window
        self.hide()
        return True  # hide instead of destroying: the window is reused
