"""Management panel: profiles, automatic mode, revert policy and location.

Unlike the popup panel, this is a normal decorated window: it does not hide on
focus loss, because values get typed and dropdowns get used here.
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk  # noqa: E402

from ..config import REVERT_NEVER, REVERT_NEXT_TRANSITION  # noqa: E402
from ..engine import ALL  # noqa: E402
from .style import install_css  # noqa: E402

# Same wording as the panel: they answer "how long does a change last?".
REVERT_OPTIONS = [
    (REVERT_NEXT_TRANSITION, "Until the next sunrise or sunset"),
    (REVERT_NEVER, "Until I change it"),
]

REVERT_HINT = (
    "What happens by default when you pin a profile or a manual brightness on "
    "this monitor. It can be overridden per adjustment from the panel."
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
        self.set_default_size(520, 560)
        self.set_border_width(0)
        self.connect("delete-event", self._on_close)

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
            container.pack_start(page, False, False, 0)
            scroller.add(container)
            self._notebook.append_page(scroller, Gtk.Label(label=title))

    # --------------------------------------------------------------- refresh

    def refresh(self) -> None:
        """Rebuilds the three tabs from the current configuration."""
        self._build_monitors()
        self._build_profiles()
        self._build_general()
        self.show_all()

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

            self._monitors_page.pack_start(
                Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 6
            )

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
        self.controller.reapply()

    # -------------------------------------------------------------- profiles

    def _build_profiles(self) -> None:
        self._clear(self._profiles_page)
        profiles = self.controller.config.profiles

        self._profiles_page.pack_start(_section("Saved profiles"), False, False, 0)
        note = Gtk.Label(
            label="The name and value are saved when the field loses focus.", xalign=0
        )
        note.get_style_context().add_class("monitune-status")
        self._profiles_page.pack_start(note, False, False, 0)

        for name, value in list(profiles.items()):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

            name_entry = Gtk.Entry()
            name_entry.set_text(name)
            name_entry.set_hexpand(True)
            name_entry.connect("activate", self._on_rename, name)
            name_entry.connect("focus-out-event", self._on_rename_focus, name)
            row.pack_start(name_entry, True, True, 0)

            spin = Gtk.SpinButton.new_with_range(0, 100, 1)
            spin.set_value(value)
            spin.connect("value-changed", self._on_profile_value, name)
            row.pack_start(spin, False, False, 0)

            delete = Gtk.Button.new_from_icon_name(
                "user-trash-symbolic", Gtk.IconSize.BUTTON
            )
            delete.set_tooltip_text(f"Delete the {name} profile")
            delete.connect("clicked", self._on_delete_profile, name)
            row.pack_start(delete, False, False, 0)

            self._profiles_page.pack_start(row, False, False, 0)

        add = Gtk.Button(label="Add profile")
        add.connect("clicked", self._on_add_profile)
        self._profiles_page.pack_start(add, False, False, 8)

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
        self.controller.config["profiles"] = renamed
        # Monitors using the old profile must follow it to its new name.
        for monitor in self.controller.config.monitors.values():
            if monitor.get("profile") == old_name:
                monitor["profile"] = new_name
        self.controller.save_config()
        self.refresh()
        self.controller.refresh_ui()

    def _on_profile_value(self, spin, name: str) -> None:
        self.controller.config.profiles[name] = int(spin.get_value())
        self.controller.save_config()
        self.controller.reapply()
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

        profiles.pop(name, None)
        for entry in self.controller.config.monitors.values():
            if entry.get("profile") == name:
                entry["profile"] = None
                if entry.get("mode") == "profile":
                    entry["mode"] = "auto"
        self.controller.save_config()
        self.refresh()
        self.controller.reapply()
        self.controller.refresh_ui()

    def _on_add_profile(self, _button) -> None:
        profiles = self.controller.config.profiles
        base, index = "New", 1
        name = base
        while name in profiles:
            index += 1
            name = f"{base} {index}"
        profiles[name] = 50
        self.controller.save_config()
        self.refresh()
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
        self.controller.reapply()

    def _on_location(self, spin, field: str) -> None:
        self.controller.config["location"][field] = round(spin.get_value(), 4)
        self.controller.save_config()
        self.controller.reapply()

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
        self.controller.reapply()

    def _on_scroll_step(self, spin) -> None:
        self.controller.config["tray"]["scroll_step"] = int(spin.get_value())
        self.controller.save_config()

    def _on_scroll_target(self, combo, targets) -> None:
        index = combo.get_active()
        if 0 <= index < len(targets):
            self.controller.config["tray"]["scroll_target"] = targets[index][0]
            self.controller.save_config()

    def _on_close(self, *_args) -> bool:
        self.hide()
        return True  # hide instead of destroying: the window is reused
