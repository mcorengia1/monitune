"""Tray icon: quick access without opening the panel.

Uses `XApp.StatusIcon` when available (it is the native Linux Mint API and
draws straight into the Cinnamon panel) and falls back to
`AyatanaAppIndicator3` on other desktops.

The icon is the only graphical way to open the panel, so without it Monitune is
only manageable from the terminal (`monitune show`). Automatic brightness keeps
working either way, since the daemon handles that.

As a useful side effect, the icon doubles as diagnostics: if the daemon died,
its absence from the panel makes that obvious right away.
"""

from __future__ import annotations

import logging
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

from ..config import MODE_AUTO, MODE_PROFILE, PROFILE_DYNAMIC  # noqa: E402
from ..engine import ALL  # noqa: E402

log = logging.getLogger(__name__)

ICON_DIR = Path(__file__).resolve().parent.parent.parent / "icons"

ICON_BY_MODE = {
    "auto": "monitune-auto-symbolic",
    "manual": "monitune-manual-symbolic",
    "profile": "monitune-profile-symbolic",
}

# Scroll events arrive dozens per second, but every DDC write takes ~0.4s.
# Without coalescing, the queue saturates and the brightness trails behind the
# mouse. The delta is accumulated and written once when scrolling stops.
SCROLL_COALESCE_MS = 150


def _resolve_icon(mode: str) -> str:
    """Icon theme name, or an absolute path if it is not installed yet."""
    name = ICON_BY_MODE.get(mode, ICON_BY_MODE["auto"])
    theme = Gtk.IconTheme.get_default()
    if theme is not None and theme.has_icon(name):
        return name
    local = ICON_DIR / f"{name}.svg"
    return str(local) if local.exists() else "display-brightness-symbolic"


class Tray:
    """Tray icon, on whichever backend is available."""

    def __init__(self, controller):
        self.controller = controller
        self._backend = None
        self._kind = "none"
        self._menu: Gtk.Menu | None = None
        self._scroll_delta = 0
        self._scroll_timer: int | None = None
        self._profiles: dict[str, str] = {}  # name -> kind, the menu structure
        self._profile_items: dict[str, Gtk.MenuItem] = {}

        if self._init_xapp():
            self._kind = "xapp"
        elif self._init_appindicator():
            self._kind = "appindicator"
        else:
            log.warning(
                "No tray support (XApp and AyatanaAppIndicator3 are both missing); "
                "the panel can only be opened with 'monitune show'"
            )

    @property
    def available(self) -> bool:
        return self._backend is not None

    # -------------------------------------------------------------- backends

    def _init_xapp(self) -> bool:
        try:
            gi.require_version("XApp", "1.0")
            from gi.repository import XApp
        except (ImportError, ValueError):
            return False

        icon = XApp.StatusIcon()
        icon.set_name("monitune")
        icon.set_icon_name(_resolve_icon(MODE_AUTO))
        # With no primary menu, a left click emits `activate` instead of opening
        # a menu: that way a left click opens the panel, as expected.
        icon.connect("activate", self._on_activate)
        icon.connect("scroll-event", self._on_xapp_scroll)
        icon.connect("state-changed", self._on_state_changed)
        self._backend = icon
        return True

    def _init_appindicator(self) -> bool:
        try:
            gi.require_version("AyatanaAppIndicator3", "0.1")
            from gi.repository import AyatanaAppIndicator3 as AppIndicator
        except (ImportError, ValueError):
            return False

        indicator = AppIndicator.Indicator.new(
            "monitune",
            _resolve_icon(MODE_AUTO),
            AppIndicator.IndicatorCategory.HARDWARE,
        )
        indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self._backend = indicator
        self._appindicator_module = AppIndicator
        return True

    def _on_state_changed(self, _icon, state) -> None:
        # Useful when diagnosing bug reports: it says whether the icon is drawn
        # natively, over StatusNotifier, or not supported by the desktop.
        log.info("Tray icon state: %s", state.value_nick)

    # ---------------------------------------------------------------- scroll

    def _on_xapp_scroll(self, _icon, amount, direction, _time) -> None:
        from gi.repository import XApp

        step = int(self.controller.scroll_step())
        if direction == XApp.ScrollDirection.UP:
            self._queue_scroll(step * max(1, abs(amount) or 1))
        elif direction == XApp.ScrollDirection.DOWN:
            self._queue_scroll(-step * max(1, abs(amount) or 1))

    def _queue_scroll(self, delta: int) -> None:
        """Accumulates the delta and schedules a single write once it stops."""
        self._scroll_delta += delta
        if self._scroll_timer is not None:
            GLib.source_remove(self._scroll_timer)
        self._scroll_timer = GLib.timeout_add(SCROLL_COALESCE_MS, self._flush_scroll)

    def _flush_scroll(self) -> bool:
        self._scroll_timer = None
        delta, self._scroll_delta = self._scroll_delta, 0
        if delta:
            self.controller.adjust(self.controller.scroll_target(), delta)
        return False  # do not repeat

    # ------------------------------------------------------------------ menu

    def _on_activate(self, _icon, button, _time) -> None:
        self.controller.toggle_panel()

    @staticmethod
    def _profile_label(name: str, info: dict) -> str:
        value = info.get("value")
        if info.get("kind") == PROFILE_DYNAMIC:
            return f"   {name} — {value}% (scheduled)"
        return f"   {name} — {value}%"

    def build_menu(self, status: dict) -> None:
        """(Re)builds the context menu with the current profiles.

        The structure is rebuilt only when the profiles themselves change;
        a scheduled profile's drifting number is written into the existing
        labels instead, so the menu is not thrown away every few minutes.
        """
        if not self.available:
            return
        profiles = status.get("profiles", {})
        structure = {name: info.get("kind") for name, info in profiles.items()}

        if structure == self._profiles and self._menu is not None:
            for name, item in self._profile_items.items():
                if name in profiles:
                    item.set_label(self._profile_label(name, profiles[name]))
            return

        self._profiles = structure
        self._profile_items = {}

        menu = Gtk.Menu()

        header = Gtk.MenuItem(label="Apply to all monitors")
        header.set_sensitive(False)
        menu.append(header)

        for name, info in profiles.items():
            item = Gtk.MenuItem(label=self._profile_label(name, info))
            item.connect("activate", self._on_profile, name)
            self._profile_items[name] = item
            menu.append(item)

        menu.append(Gtk.SeparatorMenuItem())

        auto_item = Gtk.MenuItem(label="Back to automatic")
        auto_item.connect("activate", lambda *_: self.controller.set_auto(ALL))
        menu.append(auto_item)

        sync_item = Gtk.MenuItem(label="Sync monitors")
        sync_item.connect("activate", lambda *_: self.controller.sync())
        menu.append(sync_item)

        menu.append(Gtk.SeparatorMenuItem())

        panel_item = Gtk.MenuItem(label="Open panel")
        panel_item.connect("activate", lambda *_: self.controller.toggle_panel())
        menu.append(panel_item)

        settings_item = Gtk.MenuItem(label="Preferences")
        settings_item.connect("activate", lambda *_: self.controller.open_settings())
        menu.append(settings_item)

        menu.append(Gtk.SeparatorMenuItem())

        quit_item = Gtk.MenuItem(label="Quit Monitune")
        quit_item.connect("activate", lambda *_: self.controller.quit())
        menu.append(quit_item)

        menu.show_all()
        self._menu = menu

        if self._kind == "xapp":
            self._backend.set_secondary_menu(menu)
        else:
            # AppIndicator does not tell clicks apart: the menu is the primary one.
            self._backend.set_menu(menu)

    def _on_profile(self, _item, name: str) -> None:
        self.controller.set_profile(ALL, name)

    # --------------------------------------------------------------- refresh

    def update(self, status: dict) -> None:
        """Reflects the current state in the icon, label and tooltip."""
        if not self.available:
            return
        self.build_menu(status)

        monitors = status.get("monitors", [])
        if not monitors:
            tooltip = "Monitune — no monitors detected"
            label = ""
            mode = MODE_AUTO
        else:
            modes = {m["mode"] for m in monitors}
            mode = monitors[0]["mode"] if len(modes) == 1 else MODE_PROFILE
            values = [m["brightness"] for m in monitors if m["brightness"] is not None]
            label = f"{values[0]}%" if len(set(values)) == 1 and values else ""
            tooltip = "Monitune\n" + "\n".join(
                f"{m['label']}: {m['description']}" for m in monitors
            )

        icon = _resolve_icon(mode)
        if self._kind == "xapp":
            self._backend.set_icon_name(icon)
            self._backend.set_label(f" {label}" if label else "")
            self._backend.set_tooltip_text(tooltip)
        else:
            self._backend.set_icon_full(icon, "Monitune")
            self._backend.set_title(tooltip)
