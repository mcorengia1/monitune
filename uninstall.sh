#!/usr/bin/env bash
#
# Monitune uninstaller. Reverts everything install.sh did.
# The user's configuration is only deleted on explicit confirmation.

set -uo pipefail

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"

INSTALL_DIR="$DATA_HOME/monitune"
ICON_DIR="$DATA_HOME/icons/hicolor/scalable/status"
AUTOSTART="$CONFIG_HOME/autostart/monitune.desktop"
CONFIG_DIR="$CONFIG_HOME/monitune"
LAUNCHER="$HOME/.local/bin/monitune"

BOLD=$'\033[1m'; GREEN=$'\033[32m'; YELLOW=$'\033[33m'; OFF=$'\033[0m'
step() { printf '\n%s==> %s%s\n' "$BOLD" "$1" "$OFF"; }
ok()   { printf '    %s✓%s %s\n' "$GREEN" "$OFF" "$1"; }
warn() { printf '    %s!%s %s\n' "$YELLOW" "$OFF" "$1"; }

step "Stopping Monitune"
if [ -x "$LAUNCHER" ]; then
    "$LAUNCHER" quit >/dev/null 2>&1 && ok "daemon stopped" || warn "it was not running"
else
    pkill -f 'monitune.daemon' >/dev/null 2>&1 && ok "daemon stopped" || warn "it was not running"
fi

step "Removing files"
rm -f "$AUTOSTART" && ok "autostart removed"
rm -f "$LAUNCHER" && ok "command removed"
rm -rf "$INSTALL_DIR" && ok "code removed"
rm -f "$ICON_DIR"/monitune-*.svg && ok "icons removed"
command -v gtk-update-icon-cache >/dev/null 2>&1 && \
    gtk-update-icon-cache -f -t "$DATA_HOME/icons/hicolor" >/dev/null 2>&1

step "User configuration"
if [ -d "$CONFIG_DIR" ]; then
    echo "    Your profiles and settings live in: $CONFIG_DIR"
    if [ -t 0 ]; then
        read -r -p "    Delete them too? [y/N] " reply
        if [[ "$reply" =~ ^[Yy]$ ]]; then
            rm -rf "$CONFIG_DIR" && ok "configuration deleted"
        else
            ok "configuration kept"
        fi
    else
        ok "configuration kept (no interactive terminal)"
    fi
fi

step "Done"
echo "    Monitune has been uninstalled."
echo "    Note: the monitors keep whatever brightness they have; adjust it"
echo "    with the monitor buttons or by reinstalling Monitune."
echo
