"""Shared interface styles."""

CSS = """
.monitune-panel {
    background-color: @theme_bg_color;
    border: 1px solid alpha(@theme_fg_color, 0.18);
    border-radius: 12px;
}
.monitune-header {
    font-size: 13px;
    font-weight: bold;
}
.monitune-status {
    font-size: 11px;
    opacity: 0.72;
}
.monitune-profile {
    padding: 8px 4px;
    min-width: 84px;
}
/* Marks the tentative selection: not applied to the monitor yet. */
.monitune-selected {
    background-image: none;
    background-color: alpha(@theme_selected_bg_color, 0.85);
    color: @theme_selected_fg_color;
    font-weight: bold;
}
.monitune-pending {
    font-size: 11px;
    color: #e5a50a;
}
.monitune-error {
    font-size: 11px;
    color: #e01b24;
}
.monitune-value {
    font-size: 12px;
    font-weight: bold;
    min-width: 46px;
}
/* The colour temperature slider reads as warm-to-neutral at a glance. */
.monitune-warmth trough {
    background-image: linear-gradient(to right, #ff9329, #ffd6aa, #fff9f2);
    min-height: 6px;
}
.monitune-warmth highlight {
    background-image: none;
    background-color: transparent;
}
.monitune-section {
    font-size: 11px;
    opacity: 0.6;
}
"""


def install_css() -> None:
    """Loads the CSS once for the whole application."""
    from gi.repository import Gdk, Gtk

    provider = Gtk.CssProvider()
    provider.load_from_data(CSS.encode())
    screen = Gdk.Screen.get_default()
    if screen is not None:
        Gtk.StyleContext.add_provider_for_screen(
            screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
