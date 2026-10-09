# Monitune

Adjusts the brightness of your external monitors on its own as the day goes by,
exactly as if you were pressing the monitor's physical buttons. Brighter by day,
dimmer at night, with a gradual transition around the sunrise and sunset
computed for your real location.

<p align="center">
  <img src="docs/panel.png" alt="The Monitune panel" width="500">
</p>

It works over **DDC/CI**, the same channel the monitor's own buttons use, so it
changes the panel's real brightness: it is not a software filter darkening the
image. That means genuinely less light emitted, not just darker pixels.

## What it does

- **Automatic mode**: recomputes brightness from the solar time at your
  location, with a smooth transition (not a jump) around sunrise and sunset.
- **Named profiles**, of two kinds. A **fixed** profile is one brightness
  (DayLight, Night, Movie and Full ship ready to use). A **scheduled** profile
  is a curve you draw by dragging points around a 24-hour graph — "07:00 at
  85%, 12:00 at 100%, 23:00 at 20%" — and the brightness ramps smoothly from
  each point to the next, on its own, all day. Four points describe a usable
  day; add twenty-four if you want to set every hour.
- **Manual brightness** with a slider, for when you want a specific value.
- **Every monitor on its own**: one can sit in automatic while the other is
  pinned to a profile. There is an "All" tab as a shortcut, but it does not
  create shared state: afterwards each monitor goes its own way.
- **Configurable automatic return**: when you pin a manual brightness or a
  profile, you choose whether it stays put forever or returns to automatic by
  itself at the next light transition. A scheduled profile is the exception: it
  already follows a timetable of its own, so it stays until you change it
  unless you ask for a return explicitly.
- **Survives cable changes**: each monitor is identified by its EDID (make,
  model and serial number), not by the port. Switching from HDMI to DisplayPort,
  moving the cable or rebooting does not lose its settings.

## Requirements

| | |
|---|---|
| System | Linux with X11 (tested on Linux Mint 22.3 Cinnamon) |
| Monitor | External, with **DDC/CI enabled** in its physical menu |
| Packages | `ddcutil`, `python3`, `python3-gi`, `gir1.2-gtk-3.0` |
| Tray | `gir1.2-xapp-1.0` (Mint/Cinnamon) or `gir1.2-ayatanaappindicator3-0.1` — the icon is the way into the panel |

It uses neither `pip` nor virtual environments: **zero Python dependencies**
beyond what the system already ships.

> Laptop monitors (the built-in panel) do not use DDC/CI and are not controlled
> by this tool; the system brightness control already works for those.

## Installation

```bash
git clone https://github.com/YOUR_USERNAME/monitune.git
cd monitune
./install.sh
```

The installer checks the dependencies, sets up I2C permissions if needed, makes
Monitune start with your session and launches it. It can be re-run at any time
(after a `git pull`, for instance) without breaking anything.

To install without starting alongside the session:

```bash
MONITUNE_NO_AUTOSTART=1 ./install.sh
```

## Usage

**From the tray icon**, which is the usual way:

| Action | Result |
|---|---|
| Left click | Opens the panel |
| Right click | Quick menu: profiles, back to automatic, sync |
| Mouse wheel | Raises or lowers the brightness instantly |

The panel appears on the screen where the mouse pointer is, and closes with
`Escape` or by clicking outside.

**From the terminal:**

```bash
monitune status                 # state of every monitor
monitune profiles               # every profile, with its schedule
monitune profile Night          # apply a profile to all of them
monitune set 45                 # manual brightness
monitune adjust -10             # 10% down
monitune auto                   # back to automatic mode
monitune sync                   # detect monitors again
```

Every command takes `--target` to aim at a single monitor, using the key that
`monitune status` prints:

```bash
monitune profile Movie --target "BNQ:BenQ GW2283:XAL01040019"
monitune set 60 --target "ACR:KG271U N3:35110EAD23W01" --revert never
```

> If `monitune` is not found, add `~/.local/bin` to your `PATH` or use the full
> path: `~/.local/bin/monitune`. Autostart does not depend on `PATH`.

## How automatic mode works

Brightness travels from the minimum (night) to the maximum (day) along a smooth
curve centered on each solar event:

```
 max ─────────╮                        ╭─────────
              ╲                      ╱
              ╲                    ╱
 min ──────────╰────────╮╭────────╯
       SUNSET            night        SUNRISE
        ←60min→                      ←60min→
```

The times are computed with the NOAA solar algorithm from your latitude and
longitude, so they follow the sun's real cycle throughout the year instead of
using fixed time slots.

**The location is detected automatically** from the system timezone: `tzdata`
already ships the coordinates of every zone, so there is nothing to configure
and no network lookup. You can fine-tune it in Preferences if you want more
precision.

The defaults (85% by day, 20% at night, a 60-minute transition on each side) are
changed per monitor from **Preferences → Monitors**.

## How long does a change last?

When you pin a profile or a manual brightness, that monitor stops following
daylight. The panel's dropdown decides what happens next:

| Option | What it does |
|---|---|
| **Until I change it** | The value stays pinned indefinitely |
| **Until the next sunrise or sunset** | Returns to automatic mode on its own at the next light transition |
| **Use my default preference** | Whatever you configured in Preferences for that monitor |

This is handy when, say, you dim the screen to watch a film at night: with the
second option, the next morning the monitor goes back to following the sun
without you having to remember. The default is configured per monitor in
**Preferences → Monitors**, and can be overridden on any individual adjustment.

When you pick "Back to automatic" the dropdown is disabled: automatic mode has
nothing to return to.

## The "Save and apply" button

Inside each tab, picking a profile or moving the slider is **only a tentative
selection**: nothing happens to the monitor until you press *Save and apply*.
While there are unapplied changes, the tab says so. That way you can look and
compare without changing anything by accident.

## Monitor detection

Monitune identifies each monitor by its EDID (`BNQ:BenQ GW2283:XAL01040019`) and
stores the I2C bus number separately, purely as a speed cache.

Detection runs again by itself when:

- an attempt to change the brightness fails, a sign that the cached bus went
  stale (you changed a cable, a port or a dock), or
- no monitor has been stored yet (first run).

You can also force it with the panel's sync button or with `monitune sync`, for
example after plugging in a new monitor.

## Configuration

Everything lives in `~/.config/monitune/config.json`, and is edited from
**Preferences** (the gear in the panel):

- **Monitors**: revert policy and automatic mode range, per monitor.
- **Profiles**: the saved profiles on the left, the selected one's editor on
  the right. Any profile switches between a fixed brightness and a schedule
  without losing the brightness it meant at that moment.

  A scheduled profile is edited on the graph itself: **drag a point** to move
  it, **click an empty spot** to add one, **right-click a point** to remove it,
  and the arrow keys nudge whichever point is selected. Three vertical markers
  show where the current time, sunrise and sunset fall on the curve, so a ramp
  can be lined up against the daylight it is meant to follow. Each point also
  gets a row underneath for setting an exact hour, minute and brightness.

  Points keep their order — one cannot be dragged past its neighbours — so two
  of them can never land on the same minute.
- **General**: default behaviour, transition length, location and tray icon
  options.

## Troubleshooting

**No monitors are detected**

1. Check that DDC/CI is **enabled in the monitor's physical menu** (usually
   under "System" or "Settings"; on some BenQ models it shows up as "DDC/CI").
2. Try `ddcutil detect`. If it says `Permission denied`, re-run `./install.sh`
   to set up the permissions, then log out and back in.
3. Some monitors only answer on one port (DisplayPort but not HDMI, say), and
   some adapters and KVMs do not pass DDC/CI through.

**The tray icon does not appear**

If the icon is missing, the most likely cause is that the daemon is not running:
start it with `monitune status` (which brings it up by itself) and see whether
an error shows up.

If the daemon is running but the icon is not there, tray support is missing:

```bash
sudo apt install gir1.2-xapp-1.0                    # Mint/Cinnamon
sudo apt install gir1.2-ayatanaappindicator3-0.1    # other desktops
```

In the meantime you can open the panel with `monitune show`. Automatic
brightness keeps working regardless, because the daemon handles it and it does
not depend on the icon.

**Brightness takes a while to change**

That is normal: every DDC/CI operation takes around 0.4 seconds per monitor. It
is a limitation of the protocol, not of the program.

**Seeing what is going on**

```bash
monitune quit
MONITUNE_LOG=DEBUG ~/.local/bin/monitune daemon
```

## Known limitations

- **X11 only.** On Wayland neither pointer-based positioning nor closing on
  focus loss work.
- **External monitors only**, with DDC/CI. Not laptop built-in panels.
- Some monitors are slow or fail on DDC/CI now and then; Monitune retries once
  and re-detects before giving up.

## Development

```bash
python3 -m monitune.selftest    # pure-logic tests, no hardware
./bin/monitune daemon           # run from the repo, without installing
```

The tests cover the solar math (against almanac values, plus polar cases), the
brightness curve, parsing of `ddcutil` output and configuration persistence.
They need no monitors attached.

| Module | Role |
|---|---|
| `ddc.py` | Talks to `ddcutil`; EDID identity and bus caching |
| `solar.py` | Sunrise and sunset (NOAA, no dependencies) |
| `curve.py` | Target brightness for the time of day, from the sun |
| `schedule.py` | Hour-by-hour curves for scheduled profiles |
| `engine.py` | Per-monitor state, modes and revert policy |
| `daemon.py` | Scheduler, control socket and interface |
| `ui/` | Popup panel, tray icon, preferences and the schedule editor |

## Uninstalling

```bash
./uninstall.sh
```

Removes autostart and the files. It asks before deleting your profiles and
settings.

## License

MIT. See [LICENSE](LICENSE).
