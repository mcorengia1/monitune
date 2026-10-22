# Monitune

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Platform: Linux X11](https://img.shields.io/badge/platform-Linux%20%28X11%29-lightgrey)
![Python 3](https://img.shields.io/badge/python-3-3776AB?logo=python&logoColor=white)

Automatic brightness for external monitors on Linux. Monitune follows the sun
at your location — brighter by day, dimmer at night, with a smooth transition
around sunrise and sunset — and changes the monitor's **real backlight** over
DDC/CI, just like its physical buttons. No overlays, no darkened pixels.

<p align="center">
  <img src="docs/panel.png" alt="The Monitune panel" width="500">
</p>

## Features

- **Follows daylight** — sunrise and sunset are computed for your location
  (detected from the system timezone, no network needed).
- **Profiles** — fixed brightness levels (Day, Night, Movie…) or a 24-hour
  curve you draw by dragging points on a graph.
- **Warmer at night** — optionally lowers the monitor's own blue and green
  gains after sunset to cut down on blue light, from a neutral 6500 K to as
  warm as 2700 K, or pinned by hand from the panel.
- **Per-monitor control** — each monitor has its own mode, range and profile.
- **Temporary overrides** — pin a brightness until you change it, or let it
  return to automatic at the next sunrise or sunset.
- **Robust identification** — monitors are tracked by EDID, so changing cables,
  ports or docks keeps their settings.
- **Tray icon and CLI** — click or scroll on the icon, or script it from the
  terminal.
- **No Python dependencies** — only packages your distro already ships.

## Requirements

- Linux with **X11** (developed on Linux Mint 22 Cinnamon)
- An external monitor with **DDC/CI enabled** in its on-screen menu
- `ddcutil`, `python3`, `python3-gi`, `gir1.2-gtk-3.0`
- For the tray icon: `gir1.2-xapp-1.0` (Cinnamon) or
  `gir1.2-ayatanaappindicator3-0.1` (other desktops)

On Debian, Ubuntu or Mint:

```bash
sudo apt install ddcutil python3 python3-gi gir1.2-gtk-3.0 gir1.2-xapp-1.0
```

## Installation

```bash
git clone https://github.com/mcorengia1/monitune.git
cd monitune
./install.sh
```

The installer checks dependencies, sets up I2C permissions if needed, adds
Monitune to your session's autostart and launches it. It is safe to re-run, for
example after a `git pull`. Set `MONITUNE_NO_AUTOSTART=1` to skip autostart.

> If permissions for I2C were added, log out and back in before the first use.

## Usage

### Tray icon

| Action      | Result                                     |
|-------------|--------------------------------------------|
| Left click  | Open the panel                             |
| Right click | Quick menu: profiles, automatic mode, sync |
| Scroll      | Raise or lower the brightness              |

In the panel, choosing a profile or moving the slider is only a preview until
you press **Save and apply**. Preferences (the gear icon) let you edit
profiles, per-monitor ranges and your location.

### Command line

```bash
monitune status          # state of every monitor
monitune profiles        # list profiles
monitune profile Night   # apply a profile
monitune set 45          # pin a manual brightness
monitune adjust -10      # relative change
monitune auto            # back to automatic mode
monitune sync            # detect monitors again
monitune show            # open the panel
```

Add `--target KEY` to act on a single monitor (the key is printed by
`monitune status`), and `--revert never` to keep a change until you undo it:

```bash
monitune set 60 --target "BNQ:BenQ GW2283:XAL01040019" --revert never
```

Run `monitune --help` for the full list. If the command is not found, add
`~/.local/bin` to your `PATH`.

## How it works

Monitune runs a small background daemon. Every 10 minutes (configurable in
Preferences → General) it computes the sun's position for your coordinates
(NOAA algorithm) and sets each monitor's brightness along a smooth curve
between its night minimum and day maximum, centered on sunrise and sunset. A
value is only written when it changed, so outside the transitions the monitors
are left alone. Brightness is written with `ddcutil`, so the change happens in
the monitor itself.

Defaults are 85 % by day, 20 % at night and a 60-minute transition, all
configurable per monitor.

Colour temperature works the same way and is off until you turn it on for a
monitor in Preferences. Monitune first records the monitor's colour preset and
RGB gains as its neutral, then switches it to the "User" preset and scales the
gains down along the same daylight curve (6500 K by day, 3400 K at night by
default). Whenever the temperature returns to 6500 K, the original preset is
restored. Settings are stored in
`~/.config/monitune/config.json`.

## Troubleshooting

<details>
<summary><b>No monitors are detected</b></summary>

1. Enable **DDC/CI** in the monitor's on-screen menu.
2. Run `ddcutil detect`. If you get `Permission denied`, re-run `./install.sh`
   and log out and back in.
3. Some monitors only answer on one input (e.g. DisplayPort but not HDMI), and
   some adapters, docks and KVMs do not pass DDC/CI through.

</details>

<details>
<summary><b>The tray icon does not appear</b></summary>

Check that the daemon is running with `monitune status`. If it is, install tray
support (`gir1.2-xapp-1.0` or `gir1.2-ayatanaappindicator3-0.1`). Meanwhile,
`monitune show` opens the panel; automatic brightness keeps working without
the icon.

</details>

<details>
<summary><b>Brightness changes are slow</b></summary>

Each DDC/CI operation takes around 0.4 s per monitor. This is a limit of the
protocol. Changing the colour temperature takes a few writes, so the first
warm-up of the evening can take a couple of seconds per monitor.

</details>

<details>
<summary><b>The colours look wrong after using the monitor's menu</b></summary>

Monitune remembers each monitor's colours from before it first warmed them.
If you change them from the on-screen menu afterwards, open Preferences →
Monitors and press **Reset color calibration**. It also checks again whether
the monitor supports colour control.

</details>

<details>
<summary><b>Debug logging</b></summary>

```bash
monitune quit
MONITUNE_LOG=DEBUG monitune daemon
```

</details>

## Limitations

- **X11 only.** The panel relies on pointer positioning and focus events that
  Wayland does not expose.
- **External monitors only.** Laptop panels don't speak DDC/CI; use your
  desktop's brightness control for those.
- **Colour temperature needs RGB gains over DDC/CI** (VCP 0x14 and
  0x16/0x18/0x1A). While the screen is warm, the monitor's "User" colour
  preset is in use, and anything set there by hand is replaced. If you change
  colours from the monitor's menu, use *Reset color calibration* in
  Preferences.

## Contributing

Bug reports and pull requests are welcome. Please open an issue first to
discuss larger changes.

```bash
./bin/monitune daemon           # run from the source tree, no install needed
python3 -m monitune.selftest    # run the tests (no monitor required)
```

| Module        | Role                                            |
|---------------|-------------------------------------------------|
| `ddc.py`      | `ddcutil` wrapper, EDID identity and bus cache  |
| `solar.py`    | Sunrise and sunset (NOAA, no dependencies)      |
| `curve.py`    | Target brightness for the time of day           |
| `color.py`    | Kelvin to RGB gains, colour temperature curve   |
| `schedule.py` | Curves for scheduled profiles                   |
| `engine.py`   | Per-monitor state, modes and revert policy      |
| `daemon.py`   | Scheduler and control socket                    |
| `ui/`         | Panel, tray icon, preferences, schedule editor  |

## Uninstalling

```bash
./uninstall.sh
```

Your profiles and settings are kept unless you choose to delete them.

## License

[MIT](LICENSE) © 2026 Mauro Corengia
