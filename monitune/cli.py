"""Command line client.

It deliberately does not import GTK. Starting PyGObject costs hundreds of
milliseconds, and this process only has to open a socket, send one line and exit.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time

from . import __version__
from .engine import ALL
from .ipc import NotRunning, send

# How long to wait for a freshly launched daemon to open its socket.
DAEMON_START_TIMEOUT = 10.0


def _start_daemon() -> bool:
    """Launches the daemon in the background and waits until it answers."""
    try:
        subprocess.Popen(
            [sys.executable, "-m", "monitune.daemon"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        print(f"Could not start the daemon: {exc}", file=sys.stderr)
        return False

    deadline = time.time() + DAEMON_START_TIMEOUT
    while time.time() < deadline:
        try:
            send({"cmd": "ping"}, timeout=1.0)
            return True
        except NotRunning:
            time.sleep(0.15)
    return False


def _send(payload: dict, autostart: bool = True) -> dict:
    """Sends a command, starting the daemon if needed."""
    try:
        return send(payload)
    except NotRunning:
        if not autostart:
            print("Monitune is not running.", file=sys.stderr)
            return {"ok": False}
        if not _start_daemon():
            print("Could not reach the Monitune daemon.", file=sys.stderr)
            return {"ok": False}
        try:
            return send(payload)
        except NotRunning as exc:
            print(f"Could not reach the daemon: {exc}", file=sys.stderr)
            return {"ok": False}


def _print_status(status: dict) -> None:
    monitors = status.get("monitors", [])
    if not monitors:
        print("No monitors detected.")
    else:
        width = max(len(m["label"]) for m in monitors)
        for monitor in monitors:
            brightness = monitor.get("brightness")
            value = f"{brightness:>3}%" if brightness is not None else "  ?"
            print(f"  {monitor['label']:<{width}}  {value}  {monitor['description']}")
            detail = f"      bus {monitor['bus']} · {monitor['key']}"
            if monitor.get("revert_at"):
                detail += f" · back to auto: {monitor['revert_at']}"
            print(detail)

    location = status.get("location", {})
    if location:
        print(f"\n  Location: {location.get('lat')}, {location.get('lon')} ({location.get('tz')})")
    if status.get("next_event"):
        print(f"  Next solar transition: {status['next_event']}")
    profiles = status.get("profiles", {})
    if profiles:
        print("  Profiles: " + ", ".join(
            _profile_summary(name, info) for name, info in profiles.items()
        ))
    if status.get("error"):
        print(f"\n  Last error: {status['error']}", file=sys.stderr)


def _profile_summary(name: str, info: dict) -> str:
    """One profile on a single line. A schedule shows what it means now."""
    value = info.get("value")
    if info.get("kind") == "dynamic":
        return f"{name} {value}% (scheduled)"
    return f"{name} {value}%"


def _print_profiles(status: dict) -> None:
    """Every profile, with the whole curve for the scheduled ones."""
    profiles = status.get("profiles", {})
    if not profiles:
        print("No profiles.")
        return

    width = max(len(name) for name in profiles)
    for name, info in profiles.items():
        value = info.get("value")
        if info.get("kind") == "dynamic":
            print(f"  {name:<{width}}  {value:>3}%  scheduled, right now")
            for point in info.get("points", []):
                minute, point_value = point
                print(f"      {minute // 60:02d}:{minute % 60:02d}  {point_value:>3}%")
        else:
            print(f"  {name:<{width}}  {value:>3}%  fixed")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="monitune",
        description="External monitor brightness control over DDC/CI.",
    )
    parser.add_argument(
        "--version", action="version", version=f"monitune {__version__}"
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("toggle", help="open or close the panel")
    sub.add_parser("show", help="open the panel")
    sub.add_parser("hide", help="close the panel")
    sub.add_parser("settings", help="open the preferences")
    sub.add_parser("sync", help="detect the monitors again")
    sub.add_parser("status", help="show the current state")
    sub.add_parser("profiles", help="list the profiles and their schedules")
    sub.add_parser("daemon", help="run the daemon in the foreground")
    sub.add_parser("quit", help="shut Monitune down")

    auto = sub.add_parser("auto", help="return to automatic mode")
    auto.add_argument("--target", default=ALL, help="monitor key, or 'all'")

    profile = sub.add_parser("profile", help="apply a saved profile")
    profile.add_argument("name")
    profile.add_argument("--target", default=ALL)
    profile.add_argument("--revert", choices=["never", "next_transition"])

    brightness = sub.add_parser("set", help="pin a manual brightness (0-100)")
    brightness.add_argument("value", type=int)
    brightness.add_argument("--target", default=ALL)
    brightness.add_argument("--revert", choices=["never", "next_transition"])

    adjust = sub.add_parser("adjust", help="raise or lower the brightness relatively")
    adjust.add_argument("delta", type=int, help="for example 5 or -5")
    adjust.add_argument("--target", default=ALL)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command or "status"  # with no arguments, show the state

    if command == "daemon":
        from .daemon import main as daemon_main

        return daemon_main()

    if command in ("toggle", "show", "hide", "sync", "settings", "quit"):
        response = _send({"cmd": command}, autostart=command != "quit")
    elif command == "status":
        response = _send({"cmd": "status"})
        if response.get("ok"):
            _print_status(response.get("status", {}))
    elif command == "profiles":
        response = _send({"cmd": "status"})
        if response.get("ok"):
            _print_profiles(response.get("status", {}))
    elif command == "auto":
        response = _send({"cmd": "set", "target": args.target, "mode": "auto"})
    elif command == "profile":
        response = _send(
            {
                "cmd": "set",
                "target": args.target,
                "mode": "profile",
                "profile": args.name,
                "revert": args.revert,
            }
        )
    elif command == "set":
        response = _send(
            {
                "cmd": "set",
                "target": args.target,
                "mode": "manual",
                "value": args.value,
                "revert": args.revert,
            }
        )
    elif command == "adjust":
        response = _send({"cmd": "adjust", "target": args.target, "delta": args.delta})
    else:
        parser.print_help()
        return 2

    if not response.get("ok", False):
        error = response.get("error")
        if error:
            print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
