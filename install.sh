#!/usr/bin/env bash
#
# Monitune installer. It is idempotent: it can be re-run without breaking
# anything, for example to update after a `git pull`.
#
# Optional environment variables:
#   MONITUNE_NO_AUTOSTART=1        do not start with the session

set -uo pipefail

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"

INSTALL_DIR="$DATA_HOME/monitune"
BIN_DIR="$HOME/.local/bin"
ICON_DIR="$DATA_HOME/icons/hicolor/scalable/status"
AUTOSTART_DIR="$CONFIG_HOME/autostart"
LAUNCHER="$BIN_DIR/monitune"

BOLD=$'\033[1m'; GREEN=$'\033[32m'; YELLOW=$'\033[33m'; RED=$'\033[31m'; OFF=$'\033[0m'
step()  { printf '\n%s==> %s%s\n' "$BOLD" "$1" "$OFF"; }
ok()    { printf '    %s✓%s %s\n' "$GREEN" "$OFF" "$1"; }
warn()  { printf '    %s!%s %s\n' "$YELLOW" "$OFF" "$1"; }
fail()  { printf '    %sx%s %s\n' "$RED" "$OFF" "$1"; }

NEEDS_RELOGIN=0

confirm() {
    # With no interactive terminal, assume no so scripts are never surprised.
    [ -t 0 ] || return 1
    read -r -p "    $1 [y/N] " reply
    [[ "$reply" =~ ^[Yy]$ ]]
}

# --------------------------------------------------------------- dependencies

check_dependencies() {
    step "Checking dependencies"
    local missing=()

    command -v ddcutil >/dev/null 2>&1 && ok "ddcutil" || { fail "ddcutil is missing"; missing+=(ddcutil); }
    command -v python3 >/dev/null 2>&1 && ok "python3" || { fail "python3 is missing"; missing+=(python3); }

    if python3 -c 'import gi; gi.require_version("Gtk","3.0")' 2>/dev/null; then
        ok "GTK 3 (PyGObject)"
    else
        fail "PyGObject/GTK 3 is missing"
        missing+=(python3-gi gir1.2-gtk-3.0)
    fi

    # The tray is the only graphical way to open the panel, so without it
    # Monitune is usable from the terminal only.
    if python3 -c 'import gi; gi.require_version("XApp","1.0")' 2>/dev/null; then
        ok "XApp (native Mint/Cinnamon icon)"
    elif python3 -c 'import gi; gi.require_version("AyatanaAppIndicator3","0.1")' 2>/dev/null; then
        ok "AyatanaAppIndicator3 (tray icon)"
    else
        warn "No tray support: there will be no icon, and the panel will only"
        warn "open with '$LAUNCHER show' from the terminal."
        warn "Installing it is strongly recommended:"
        echo "        sudo apt install gir1.2-xapp-1.0                    # Mint/Cinnamon"
        echo "        sudo apt install gir1.2-ayatanaappindicator3-0.1    # other desktops"
    fi

    if [ ${#missing[@]} -gt 0 ]; then
        echo
        warn "Required packages are missing. Install them with:"
        echo "        sudo apt install ${missing[*]}"
        if confirm "Install them now?"; then
            sudo apt install -y "${missing[@]}" || { fail "the installation failed"; return 1; }
        else
            fail "Cannot continue without those packages."
            return 1
        fi
    fi
    return 0
}

# ------------------------------------------------------------- I2C permissions

check_i2c() {
    step "Checking DDC/CI access to the monitors"

    if ddcutil detect --brief 2>/dev/null | grep -q '^Display'; then
        local count
        count=$(ddcutil detect --brief 2>/dev/null | grep -c '^Display')
        ok "$count monitor(s) reachable without sudo"
        return 0
    fi

    warn "No monitors were detected over DDC/CI."
    echo "    This is usually about permissions on /dev/i2c-*, or the monitor"
    echo "    having DDC/CI turned off in its physical menu."

    if ! confirm "Configure the I2C permissions (requires sudo)?"; then
        warn "Skipped. You can run this script again later."
        return 0
    fi

    # udev rule: grants access to the user of the active graphical session.
    local rule=/etc/udev/rules.d/60-monitune-i2c.rules
    if [ ! -e /usr/lib/udev/rules.d/60-ddcutil.rules ] && [ ! -e "$rule" ]; then
        echo 'SUBSYSTEM=="i2c-dev",KERNEL=="i2c-[0-9]*", ATTRS{class}=="0x030000", TAG+="uaccess"' \
            | sudo tee "$rule" >/dev/null && ok "udev rule installed at $rule"
        sudo udevadm control --reload-rules && sudo udevadm trigger
    else
        ok "the udev rule already exists"
    fi

    # The i2c group is the safety net if uaccess is not enough.
    if getent group i2c >/dev/null 2>&1; then
        if id -nG "$USER" | grep -qw i2c; then
            ok "you already belong to the i2c group"
        else
            sudo usermod -aG i2c "$USER" && ok "added to the i2c group" && NEEDS_RELOGIN=1
        fi
    fi

    # On some systems i2c-dev is not loaded on its own.
    if ! grep -qs '^i2c-dev' /etc/modules-load.d/*.conf 2>/dev/null; then
        echo 'i2c-dev' | sudo tee /etc/modules-load.d/i2c-dev.conf >/dev/null
        sudo modprobe i2c-dev 2>/dev/null
        ok "i2c-dev module enabled at boot"
    fi
    return 0
}

# --------------------------------------------------------------------- files

install_files() {
    step "Installing into $INSTALL_DIR"
    mkdir -p "$INSTALL_DIR" "$BIN_DIR" "$ICON_DIR"

    rm -rf "$INSTALL_DIR/monitune"
    cp -r "$SOURCE_DIR/monitune" "$INSTALL_DIR/"
    cp -r "$SOURCE_DIR/icons" "$INSTALL_DIR/"
    find "$INSTALL_DIR" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null
    ok "code copied"

    cp "$SOURCE_DIR"/icons/*.svg "$ICON_DIR/" 2>/dev/null
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -f -t "$DATA_HOME/icons/hicolor" >/dev/null 2>&1
    fi
    ok "icons installed into the theme"

    cat > "$LAUNCHER" <<LAUNCHEOF
#!/usr/bin/env bash
# Generated by Monitune's install.sh
exec python3 -c 'import sys; sys.path.insert(0, "$INSTALL_DIR"); from monitune.cli import main; sys.exit(main())' "\$@"
LAUNCHEOF
    chmod +x "$LAUNCHER"
    ok "command installed at $LAUNCHER"

    if ! echo "$PATH" | tr ':' '\n' | grep -qx "$BIN_DIR"; then
        warn "$BIN_DIR is not on your PATH."
        warn "To type 'monitune' in the terminal, add this to your ~/.bashrc:"
        echo "        export PATH=\"\$HOME/.local/bin:\$PATH\""
        warn "Autostart uses the full path, so it works either way."
    fi
}

# ------------------------------------------------------------------ autostart

install_autostart() {
    if [ "${MONITUNE_NO_AUTOSTART:-0}" = "1" ]; then
        step "Autostart skipped (MONITUNE_NO_AUTOSTART=1)"
        return 0
    fi
    step "Setting up autostart"
    mkdir -p "$AUTOSTART_DIR"
    cat > "$AUTOSTART_DIR/monitune.desktop" <<DESKTOPEOF
[Desktop Entry]
Type=Application
Name=Monitune
Comment=External monitor brightness control
Exec=$LAUNCHER daemon
Icon=monitune-auto-symbolic
Terminal=false
X-GNOME-Autostart-enabled=true
NoDisplay=true
DESKTOPEOF
    ok "it will start with the graphical session"
}

# --------------------------------------------------------------------- start

start_daemon() {
    step "Starting Monitune"
    "$LAUNCHER" quit >/dev/null 2>&1
    sleep 1
    setsid "$LAUNCHER" daemon >/dev/null 2>&1 &
    sleep 3

    if "$LAUNCHER" status >/dev/null 2>&1; then
        ok "Monitune is running"
        echo
        "$LAUNCHER" status
    else
        warn "The daemon has not answered yet; try: $LAUNCHER status"
    fi
}

# ---------------------------------------------------------------------- main

main() {
    printf '%s\n' "${BOLD}Monitune installer${OFF}"
    echo "External monitor brightness control over DDC/CI."

    check_dependencies || exit 1
    check_i2c
    install_files
    install_autostart
    start_daemon

    step "Done"
    echo "    Open the panel:      click the tray icon"
    echo "    From the terminal:   $LAUNCHER status"
    echo "    Uninstall:           $SOURCE_DIR/uninstall.sh"
    if [ "$NEEDS_RELOGIN" = "1" ]; then
        echo
        warn "Log out and back in for the group change to take effect."
    fi
    echo
}

main "$@"
