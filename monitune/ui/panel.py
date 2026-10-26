"""Popup panel: opened from the tray icon."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from ..color import K_STEP, NEUTRAL_K, WARMEST_K, quantize  # noqa: E402
from ..config import (  # noqa: E402
    MODE_AUTO,
    MODE_MANUAL,
    MODE_PROFILE,
    PROFILE_DYNAMIC,
)
from ..engine import ALL  # noqa: E402
from .style import install_css  # noqa: E402


def _profile_signature(profiles: dict[str, dict]) -> tuple:
    """What the profile buttons actually show, for spotting a real change.

    Rebuilding on the set of names alone would freeze a scheduled profile's
    number at whatever it was when the panel was built.
    """
    return tuple(
        (name, info.get("kind"), info.get("value"))
        for name, info in profiles.items()
    )

# How long a manual or profile change lasts before automatic mode resumes.
# The wording answers the question "until when?" so it makes sense without
# knowing the term "revert policy".
REVERT_CHOICES = [
    (None, "Use my default preference"),
    ("never", "Until I change it"),
    ("next_transition", "Until the next sunrise or sunset"),
]

REVERT_TOOLTIP = (
    "When you pin a profile or a manual brightness, this monitor stops "
    "following daylight.\n\nHere you choose whether that change stays put "
    "until you touch it, or returns to automatic mode on its own at the next "
    "sunrise or sunset.\n\nIt does not apply when you pick \"Back to "
    "automatic\"."
)

TEMP_TOOLTIP = (
    "Lowers the monitor's blue and green so the screen looks warmer, which "
    "cuts down on blue light in the evening.\n\n6500 K is the monitor's own "
    "neutral white; lower numbers are warmer. \"Follow daylight\" keeps it "
    "neutral by day and warm at night, with the range set in Preferences. "
    "Clicking it while it is on pins the temperature shown."
)


class MonitorTab(Gtk.Box):
    """One panel tab: a specific monitor, or 'All'.

    Choices made here are **tentative**: moving the slider or touching a profile
    changes nothing until Apply is pressed. That is exactly why the pending
    state is kept apart from the real one.
    """

    def __init__(self, controller, target: str, subtitle: str = ""):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.controller = controller
        self.target = target
        self.set_border_width(12)

        self._pending_mode: str | None = None
        self._pending_profile: str | None = None
        self._pending_value: int | None = None
        self._applied_mode: str | None = None
        self._applied_profile: str | None = None
        self._applied_value: int | None = None
        # The colour temperature is pending on its own: a tab can have a new
        # brightness, a new warmth, or both waiting for the same Apply.
        self._pending_temp_mode: str | None = None
        self._pending_temp_value: int | None = None
        self._applied_temp_mode: str | None = None
        self._applied_temp_value: int | None = None
        self._auto_temp_value: int | None = None
        self._updating = False
        self._profile_buttons: dict[str, Gtk.Button] = {}
        self._rendered_profiles: tuple = ()

        if subtitle:
            label = Gtk.Label(label=subtitle, xalign=0)
            label.get_style_context().add_class("monitune-status")
            self.pack_start(label, False, False, 0)

        self.pack_start(self._section("Profiles"), False, False, 0)
        self._profile_box = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            max_children_per_line=4,
            min_children_per_line=2,
            row_spacing=6,
            column_spacing=6,
            homogeneous=True,
        )
        self.pack_start(self._profile_box, False, False, 0)

        self._auto_button = Gtk.Button(label="Back to automatic")
        self._auto_button.connect("clicked", self._on_auto_clicked)
        self.pack_start(self._auto_button, False, False, 4)

        self.pack_start(self._section("Manual brightness"), False, False, 0)
        slider_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self._scale.set_draw_value(False)
        self._scale.set_hexpand(True)
        self._scale.connect("value-changed", self._on_scale_changed)
        self._value_label = Gtk.Label(label="--")
        self._value_label.get_style_context().add_class("monitune-value")
        slider_row.pack_start(self._scale, True, True, 0)
        slider_row.pack_start(self._value_label, False, False, 0)
        self.pack_start(slider_row, False, False, 0)

        self._temp_section = self._build_temperature()
        self.pack_start(self._temp_section, False, False, 0)

        self._revert_section = self._section("How long does this change last?")
        self.pack_start(self._revert_section, False, False, 0)
        self._revert_combo = Gtk.ComboBoxText()
        for _, text in REVERT_CHOICES:
            self._revert_combo.append_text(text)
        self._revert_combo.set_active(0)
        self._revert_combo.set_tooltip_text(REVERT_TOOLTIP)
        # On opening, the dropdown takes focus and the panel gets focus-out.
        # Without telling the window, it would close mid-interaction.
        self._revert_combo.connect("notify::popup-shown", self._on_popup_shown)
        self.pack_start(self._revert_combo, False, False, 0)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._pending_label = Gtk.Label(label="", xalign=0)
        self._pending_label.get_style_context().add_class("monitune-pending")
        footer.pack_start(self._pending_label, True, True, 0)

        self._apply_button = Gtk.Button(label="Save and apply")
        self._apply_button.get_style_context().add_class("suggested-action")
        self._apply_button.connect("clicked", self._on_apply_clicked)
        footer.pack_end(self._apply_button, False, False, 0)
        self.pack_end(footer, False, False, 0)

    def _build_temperature(self) -> Gtk.Box:
        """The colour temperature controls, hidden where warming is off.

        `no_show_all` keeps the panel's show_all from revealing them on a
        monitor without colour control; `refresh` decides instead.
        """
        section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        section.pack_start(self._section("Color temperature"), False, False, 0)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        # Warm on the left, neutral on the right: sliding left means "warmer".
        self._temp_scale = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL, WARMEST_K, NEUTRAL_K, K_STEP
        )
        self._temp_scale.set_draw_value(False)
        self._temp_scale.set_hexpand(True)
        self._temp_scale.set_tooltip_text(TEMP_TOOLTIP)
        self._temp_scale.get_style_context().add_class("monitune-warmth")
        self._temp_scale.connect("value-changed", self._on_temp_scale_changed)
        self._temp_label = Gtk.Label(label="--")
        self._temp_label.get_style_context().add_class("monitune-value")
        row.pack_start(self._temp_scale, True, True, 0)
        row.pack_start(self._temp_label, False, False, 0)
        section.pack_start(row, False, False, 0)

        self._temp_auto_button = Gtk.Button(label="Follow daylight")
        self._temp_auto_button.set_tooltip_text(TEMP_TOOLTIP)
        self._temp_auto_button.connect("clicked", self._on_temp_auto_clicked)
        section.pack_start(self._temp_auto_button, False, False, 0)

        for child in section.get_children():
            child.show_all()
        section.set_no_show_all(True)
        return section

    def _on_popup_shown(self, combo, _param) -> None:
        """Shields the focus-based close while the dropdown is open."""
        panel = self.get_toplevel()
        if isinstance(panel, Panel):
            panel.set_ignore_focus_out(combo.get_property("popup-shown"))

    @staticmethod
    def _section(text: str) -> Gtk.Label:
        label = Gtk.Label(label=text.upper(), xalign=0)
        label.get_style_context().add_class("monitune-section")
        return label

    # ------------------------------------------------------------- profiles

    def rebuild_profiles(self, profiles: dict[str, dict]) -> None:
        """Rebuilds the profile buttons (they change from Preferences)."""
        for child in self._profile_box.get_children():
            self._profile_box.remove(child)
        self._profile_buttons.clear()

        for name, info in profiles.items():
            button = Gtk.Button()
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            title = Gtk.Label(label=name)
            # A scheduled profile shows what it means right now, flagged so the
            # number does not read as something fixed.
            scheduled = info.get("kind") == PROFILE_DYNAMIC
            caption = f"{info.get('value')}%" + (" · sched." if scheduled else "")
            percent = Gtk.Label(label=caption)
            percent.get_style_context().add_class("monitune-status")
            box.pack_start(title, False, False, 0)
            box.pack_start(percent, False, False, 0)
            button.add(box)
            button.get_style_context().add_class("monitune-profile")
            if scheduled:
                button.set_tooltip_text(
                    f"{name} follows a schedule; it is at {info.get('value')}% "
                    "right now and keeps moving through the day."
                )
            button.connect("clicked", self._on_profile_clicked, name)
            self._profile_buttons[name] = button
            self._profile_box.add(button)
        self._profile_box.show_all()
        self._rendered_profiles = _profile_signature(profiles)

    # ----------------------------------------------------------- real state

    def refresh(self, info: dict, profiles: dict[str, dict]) -> None:
        """Syncs the widgets with the real state and drops anything pending."""
        # Compared on the values too, not just the names: a scheduled profile's
        # number drifts through the day and the button has to keep up.
        if _profile_signature(profiles) != self._rendered_profiles:
            self.rebuild_profiles(profiles)

        self._updating = True
        # May arrive as None from the "All" tab when the monitors differ.
        self._applied_mode = info.get("mode") or None
        self._applied_profile = info.get("profile")
        value = info.get("brightness")
        if value is None:
            value = info.get("target")
        self._applied_value = value

        self._pending_mode = None
        self._pending_profile = None
        self._pending_value = None

        if value is not None:
            self._scale.set_value(value)
            self._value_label.set_text(f"{int(value)}%")
        else:
            # Unknown state (monitors disagree): the slider sits in the middle,
            # not at zero, so a stray click does not black out the screen.
            self._scale.set_value(50)
            self._value_label.set_text("--")

        available = info.get("temp_available")
        if available is None:
            available = bool(info.get("temp_enabled") and info.get("temp_supported"))
        self._temp_section.set_visible(available)
        self._applied_temp_mode = info.get("temp_mode") or None
        self._pending_temp_mode = None
        self._pending_temp_value = None
        kelvin = info.get("temperature")
        if kelvin is None:
            kelvin = info.get("temp_target")
        self._applied_temp_value = int(kelvin) if kelvin is not None else None
        auto_kelvin = info.get("temp_auto")
        self._auto_temp_value = int(auto_kelvin) if auto_kelvin is not None else None
        if kelvin is not None:
            self._temp_scale.set_value(kelvin)
            self._temp_label.set_text(f"{int(kelvin)} K")
        else:
            self._temp_scale.set_value(NEUTRAL_K)
            self._temp_label.set_text("--")

        revert = info.get("revert")
        index = next(
            (i for i, (key, _) in enumerate(REVERT_CHOICES) if key == revert), 0
        )
        self._revert_combo.set_active(index)
        self._updating = False
        self._update_indicators()

    def _update_indicators(self) -> None:
        """Highlights the tentative choice and flags unapplied changes."""
        mode = self._pending_mode or self._applied_mode
        profile = (
            self._pending_profile
            if self._pending_mode == MODE_PROFILE
            else (self._applied_profile if mode == MODE_PROFILE else None)
        )

        for name, button in self._profile_buttons.items():
            context = button.get_style_context()
            if mode == MODE_PROFILE and name == profile:
                context.add_class("monitune-selected")
            else:
                context.remove_class("monitune-selected")

        auto_context = self._auto_button.get_style_context()
        if mode == MODE_AUTO:
            auto_context.add_class("monitune-selected")
        else:
            auto_context.remove_class("monitune-selected")

        temp_mode = self._pending_temp_mode or self._applied_temp_mode
        temp_context = self._temp_auto_button.get_style_context()
        if temp_mode == MODE_AUTO:
            temp_context.add_class("monitune-selected")
        else:
            temp_context.remove_class("monitune-selected")

        # Going back to automatic does not "last": the monitor starts following
        # daylight, so the question is meaningless and the control is disabled.
        # A pinned warmth does last, so it keeps the question alive.
        applies = mode != MODE_AUTO or self._pending_temp_mode == MODE_MANUAL
        self._revert_combo.set_sensitive(applies)
        self._revert_section.set_sensitive(applies)

        dirty = self._pending_mode is not None or self._pending_temp_mode is not None
        self._pending_label.set_text("Not applied" if dirty else "")
        self._apply_button.set_sensitive(dirty)

    # ---------------------------------------------------------- interaction

    def _on_profile_clicked(self, _button, name: str) -> None:
        self._pending_mode = MODE_PROFILE
        self._pending_profile = name
        self._updating = True
        self._scale.set_value(self.controller.profile_value(name))
        self._value_label.set_text(f"{self.controller.profile_value(name)}%")
        self._updating = False
        self._update_indicators()

    def _on_auto_clicked(self, _button) -> None:
        self._pending_mode = MODE_AUTO
        self._pending_profile = None
        self._update_indicators()

    def _on_scale_changed(self, scale) -> None:
        value = int(scale.get_value())
        self._value_label.set_text(f"{value}%")
        if self._updating:
            return
        self._pending_mode = MODE_MANUAL
        self._pending_value = value
        self._update_indicators()

    def _on_temp_scale_changed(self, scale) -> None:
        kelvin = quantize(scale.get_value())
        self._temp_label.set_text(f"{kelvin} K")
        if self._updating:
            return
        self._pending_temp_mode = MODE_MANUAL
        self._pending_temp_value = kelvin
        self._update_indicators()

    def _on_temp_auto_clicked(self, _button) -> None:
        # A toggle: on, it pins the temperature showing right now; off, it goes
        # back to following daylight. Toggling back to what is applied is no
        # change at all, so nothing is left pending.
        if (self._pending_temp_mode or self._applied_temp_mode) == MODE_AUTO:
            mode, kelvin = MODE_MANUAL, quantize(self._temp_scale.get_value())
        else:
            mode, kelvin = MODE_AUTO, None
        unchanged = mode == self._applied_temp_mode and (
            mode == MODE_AUTO or kelvin == self._applied_temp_value
        )
        self._pending_temp_mode = None if unchanged else mode
        self._pending_temp_value = None if unchanged else kelvin
        if mode == MODE_AUTO and self._auto_temp_value is not None:
            # Show where daylight puts it, so the slider never lies about
            # what Apply will do.
            self._updating = True
            self._temp_scale.set_value(self._auto_temp_value)
            self._temp_label.set_text(f"{self._auto_temp_value} K")
            self._updating = False
        self._update_indicators()

    def _on_apply_clicked(self, _button) -> None:
        mode = self._pending_mode
        if mode is None and self._pending_temp_mode is None:
            return
        index = self._revert_combo.get_active()
        revert = REVERT_CHOICES[index][0] if 0 <= index < len(REVERT_CHOICES) else None

        self._apply_button.set_sensitive(False)
        self._pending_label.set_text("Applying…")
        self.controller.apply_change(
            target=self.target,
            mode=mode,
            value=self._pending_value,
            profile=self._pending_profile,
            revert=revert,
            temp_mode=self._pending_temp_mode,
            temp_value=self._pending_temp_value,
        )


class Panel(Gtk.Window):
    """The main popup window.

    It is built once when the daemon starts and afterwards only shown and
    hidden: constructing GTK every time it opens would add a very noticeable
    300-400 ms.
    """

    def __init__(self, controller):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.controller = controller
        self._tabs: dict[str, MonitorTab] = {}
        self._ignore_focus_out = False

        install_css()
        self.set_title("Monitune")
        self.set_decorated(False)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_type_hint(Gdk.WindowTypeHint.DIALOG)
        self.set_resizable(False)
        self.set_default_size(420, -1)
        self.get_style_context().add_class("monitune-panel")
        Gtk.Window.set_default_icon_name("monitune-auto-symbolic")

        self.connect("key-press-event", self._on_key_press)
        self.connect("focus-out-event", self._on_focus_out)
        self.connect("delete-event", lambda *_: self.hide_panel() or True)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        outer.set_border_width(10)
        self.add(outer)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._title = Gtk.Label(label="Monitune", xalign=0)
        self._title.get_style_context().add_class("monitune-header")
        self._status = Gtk.Label(label="", xalign=0)
        self._status.get_style_context().add_class("monitune-status")
        self._status.set_line_wrap(True)
        title_box.pack_start(self._title, False, False, 0)
        title_box.pack_start(self._status, False, False, 0)
        header.pack_start(title_box, True, True, 0)

        self._sync_button = Gtk.Button.new_from_icon_name(
            "view-refresh-symbolic", Gtk.IconSize.BUTTON
        )
        self._sync_button.set_tooltip_text("Sync monitors")
        self._sync_button.connect("clicked", lambda *_: self.controller.sync())
        header.pack_end(self._sync_button, False, False, 0)

        settings_button = Gtk.Button.new_from_icon_name(
            "emblem-system-symbolic", Gtk.IconSize.BUTTON
        )
        settings_button.set_tooltip_text("Preferences")
        settings_button.connect("clicked", self._on_settings_clicked)
        header.pack_end(settings_button, False, False, 0)

        outer.pack_start(header, False, False, 0)
        outer.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 8)

        self._notebook = Gtk.Notebook()
        self._notebook.set_scrollable(True)
        outer.pack_start(self._notebook, True, True, 0)

        self._error = Gtk.Label(label="", xalign=0)
        self._error.get_style_context().add_class("monitune-error")
        self._error.set_line_wrap(True)
        self._error.set_no_show_all(True)
        outer.pack_end(self._error, False, False, 4)

    # ------------------------------------------------------------- contents

    def rebuild(self, status: dict) -> None:
        """Rebuilds the tabs to match the detected monitors."""
        monitors = status.get("monitors", [])
        wanted = [ALL] + [m["key"] for m in monitors]

        if list(self._tabs) != wanted:
            for child in self._notebook.get_children():
                self._notebook.remove(child)
            self._tabs.clear()

            all_tab = MonitorTab(
                self.controller, ALL, "Applies to all; afterwards each one goes its own way."
            )
            self._tabs[ALL] = all_tab
            self._notebook.append_page(all_tab, Gtk.Label(label="All"))

            for monitor in monitors:
                tab = MonitorTab(self.controller, monitor["key"], monitor["key"])
                self._tabs[monitor["key"]] = tab
                self._notebook.append_page(tab, Gtk.Label(label=monitor["label"]))
            self._notebook.show_all()

        self.refresh(status)

    def refresh(self, status: dict) -> None:
        """Updates the header and tabs from the real state."""
        monitors = status.get("monitors", [])
        profiles = status.get("profiles", {})

        if not monitors:
            self._status.set_text("No monitors with DDC/CI brightness were detected.")
        else:
            descriptions = {m["description"] for m in monitors}
            if len(descriptions) == 1:
                # They all agree: show it as a single line.
                self._status.set_text(next(iter(descriptions)))
            else:
                self._status.set_text(
                    "\n".join(f"{m['label']}: {m['description']}" for m in monitors)
                )

        error = status.get("error")
        self._error.set_text(error or "")
        self._error.set_visible(bool(error))

        # The "All" tab only reflects a state when the monitors really agree.
        # If they differ no option is highlighted: marking the first one's would
        # imply a shared state that does not exist.
        combined = self._combined_state(monitors)
        if ALL in self._tabs:
            self._tabs[ALL].refresh(combined, profiles)
        for monitor in monitors:
            tab = self._tabs.get(monitor["key"])
            if tab is not None:
                tab.refresh(monitor, profiles)

    @staticmethod
    def _combined_state(monitors: list[dict]) -> dict:
        """State of the 'All' tab: only defined when every monitor agrees."""
        if not monitors:
            return {"mode": MODE_AUTO, "profile": None, "brightness": None,
                    "target": None, "revert": None, "temp_available": False}

        def shared(field):
            values = {m.get(field) for m in monitors}
            return values.pop() if len(values) == 1 else None

        return {
            "mode": shared("mode"),
            "profile": shared("profile"),
            "brightness": shared("brightness"),
            "target": shared("target"),
            "revert": shared("revert"),
            "temp_mode": shared("temp_mode"),
            "temperature": shared("temperature"),
            "temp_target": shared("temp_target"),
            "temp_auto": shared("temp_auto"),
            # Shown when any monitor can warm: the engine skips the rest.
            "temp_available": any(
                m.get("temp_enabled") and m.get("temp_supported") for m in monitors
            ),
        }

    # ------------------------------------------------------------ show/hide

    def _position_at_pointer(self) -> None:
        """Centers the window on the screen where the mouse pointer is."""
        display = Gdk.Display.get_default()
        if display is None:
            return
        seat = display.get_default_seat()
        pointer = seat.get_pointer() if seat else None
        if pointer is None:
            return
        _screen, x, y = pointer.get_position()

        monitor = display.get_monitor_at_point(x, y)
        if monitor is None:
            return
        area = monitor.get_workarea()
        _min_size, natural = self.get_preferred_size()
        width = max(natural.width, 420)
        height = natural.height
        self.move(
            area.x + max(0, (area.width - width) // 2),
            area.y + max(0, (area.height - height) // 2),
        )

    def show_panel(self) -> None:
        """Shows the panel on the pointer's screen, already in sync."""
        self.controller.refresh_ui()
        self.show_all()
        self._error.set_visible(bool(self._error.get_text()))
        self._position_at_pointer()
        self.present_with_time(Gdk.CURRENT_TIME)
        # Reposition after mapping: only then is the real size final.
        GLib.idle_add(self._position_at_pointer)

    def hide_panel(self) -> None:
        self.hide()

    def toggle(self) -> None:
        if self.get_visible():
            self.hide_panel()
        else:
            self.show_panel()

    # --------------------------------------------------------------- events

    def set_ignore_focus_out(self, ignore: bool) -> None:
        """Suspends the automatic close while a dropdown is open.

        Releasing it waits a moment: focus takes a cycle to come back to the
        window, and closing in that gap would be the very bug being avoided.
        """
        if ignore:
            self._ignore_focus_out = True
            return
        GLib.timeout_add(150, self._clear_ignore_focus_out)

    def _clear_ignore_focus_out(self) -> bool:
        self._ignore_focus_out = False
        # If the window really did lose focus meanwhile, close it now.
        if self.get_visible() and not self.is_active():
            self.hide_panel()
        return False

    def _on_key_press(self, _widget, event) -> bool:
        if event.keyval == Gdk.KEY_Escape:
            self.hide_panel()
            return True
        return False

    def _on_focus_out(self, *_args) -> bool:
        # Dropdowns (such as the revert policy one) steal focus when they open;
        # without this guard the panel would close mid-interaction.
        if self._ignore_focus_out:
            return False
        self.hide_panel()
        return False

    def _on_settings_clicked(self, _button) -> None:
        self.hide_panel()
        self.controller.open_settings()
