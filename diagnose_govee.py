"""Discover Govee LAN lights, query devStatus, flash test colors, and save config."""

from __future__ import annotations

import argparse
from pathlib import Path
import socket
import sys
import time
from typing import Any

from govee_lan import (
    CONTROL_PORT,
    DEFAULT_CONFIG_PATH,
    DEFAULT_ROLE_CONFIGS,
    GoveeDevice,
    brightness_msg,
    color_msg,
    color_wc_msg,
    create_dream_view_packet,
    disable_razer_msg,
    discover_devices,
    enable_razer_msg,
    load_config,
    query_device_status,
    save_config,
    turn_msg,
)


def format_status(status: dict[str, Any] | None) -> str:
    """Format a Govee devStatus dict into a readable single-line summary."""
    if status is None:
        return "no response (timed out on UDP 4002)"
    on_off = "ON" if status.get("onOff") == 1 else "OFF"
    brightness = status.get("brightness", "?")
    color = status.get("color") or {}
    r = color.get("r", "?")
    g = color.get("g", "?")
    b = color.get("b", "?")
    kelvin = status.get("colorTemInKelvin", 0)
    color_desc = f"{kelvin}K" if kelvin else f"RGB({r}, {g}, {b})"
    return f"power={on_off}, brightness={brightness}%, color={color_desc}"


def restore_status(sock: socket.socket, ip: str, status: dict[str, Any] | None) -> None:
    """Best-effort restore of a light's previous state after a color test."""
    if not status:
        return
    target = (ip, CONTROL_PORT)
    color = status.get("color")
    kelvin = status.get("colorTemInKelvin") or 0
    if isinstance(kelvin, int) and kelvin > 0:
        sock.sendto(color_wc_msg(0, 0, 0, color_temp_kelvin=kelvin), target)
        time.sleep(0.1)
    elif isinstance(color, dict) and all(isinstance(color.get(ch), int) for ch in ("r", "g", "b")):
        sock.sendto(color_wc_msg(color["r"], color["g"], color["b"]), target)
        time.sleep(0.1)
    if isinstance(status.get("brightness"), int) and status["brightness"] > 0:
        sock.sendto(brightness_msg(status["brightness"]), target)
        time.sleep(0.1)
    if status.get("onOff") == 0:
        sock.sendto(turn_msg(False), target)


def flash_test_colors(
    ip: str,
    previous_status: dict[str, Any] | None,
    test_razer: bool = True,
    step_delay: float = 0.6,
) -> None:
    """Flash Red -> Green -> Blue via colorwc, optionally test Razer/DreamView mode, and restore."""
    target = (ip, CONTROL_PORT)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        print(f"  -> Turning on and flashing RGB via colorwc on {ip}...")
        sock.sendto(turn_msg(True), target)
        time.sleep(0.15)
        for name, (r, g, b) in [
            ("Red", (255, 0, 0)),
            ("Green", (0, 255, 0)),
            ("Blue", (0, 0, 255)),
        ]:
            print(f"     [{name}]")
            sock.sendto(color_wc_msg(r, g, b), target)
            time.sleep(step_delay)

        if test_razer:
            print(f"  -> Testing Razer/DreamView sync mode (Cyan flash) on {ip}...")
            sock.sendto(enable_razer_msg(), target)
            try:
                time.sleep(0.15)
                # Send 10 zones of cyan so both single-zone and multi-zone lights react
                packet = create_dream_view_packet([0, 255, 255] * 10)
                sock.sendto(color_msg(packet), target)
                time.sleep(step_delay)
            finally:
                sock.sendto(disable_razer_msg(), target)
                time.sleep(0.15)

        if previous_status is not None:
            print(f"  -> Restoring previous state ({format_status(previous_status)})...")
            restore_status(sock, ip, previous_status)


def print_devices_table(devices: list[GoveeDevice]) -> None:
    """Print discovered Govee devices in a readable table."""
    print(f"\nDiscovered {len(devices)} Govee device(s):\n")
    header = f"{'#':<3} {'IP Address':<16} {'Model (SKU)':<12} {'Device ID':<26} {'WiFi FW'}"
    print(header)
    print("-" * len(header))
    for idx, dev in enumerate(devices, start=1):
        fw = dev.wifi_version_soft or dev.wifi_version_hard or "-"
        print(f"{idx:<3} {dev.ip:<16} {dev.sku or '-':<12} {dev.device or '-':<26} {fw}")
    print()


def print_troubleshooting_tips() -> None:
    """Print actionable tips when no devices are discovered."""
    print(
        "\nNo Govee devices responded to the LAN multicast scan (239.255.255.250:4001 -> 4002).\n"
        "Common things to check:\n"
        "  1. Open the Govee Home app -> select each light -> Settings -> ensure 'LAN Control' is ON.\n"
        "  2. Make sure this computer and the lights are on the same local subnet (not guest/IoT VLAN).\n"
        "  3. Check your OS firewall allows UDP ports 4001, 4002, and 4003.\n"
        "  4. If multicast is blocked on your router, try: python diagnose_govee.py --ip <LIGHT_IP>\n"
    )


def interactive_save_config(devices: list[GoveeDevice], config_path: Path) -> None:
    """Prompt the user to map discovered lights to roles and save lights_config.json."""
    if not devices:
        print("Cannot save config: no devices discovered.")
        return

    existing = load_config(config_path) or {}
    roles_cfg = dict(existing.get("roles") or {})

    print("Assign discovered devices to roles (enter number, or press Enter to skip/disable):")
    for idx, dev in enumerate(devices, start=1):
        print(f"  [{idx}] {dev.ip} ({dev.sku or 'unknown SKU'}, ID: {dev.device or 'unknown'})")

    for role in ("backlight", "top_light", "desk_light"):
        current = roles_cfg.get(role, {})
        current_hint = ""
        if current.get("device"):
            current_hint = f" [current: {current.get('sku', '')} {current.get('device')}]"
        elif current.get("ip"):
            current_hint = f" [current IP: {current.get('ip')}]"

        try:
            raw = input(
                f"Select device # for '{role}'{current_hint} (0 to disable, Enter to keep/skip): "
            ).strip()
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled config save.")
            return
        if raw == "":
            continue
        if raw == "0":
            roles_cfg[role] = {"enabled": False}
            continue
        try:
            choice = int(raw)
            if not (1 <= choice <= len(devices)):
                raise ValueError
        except ValueError:
            print(f"  Invalid selection '{raw}', skipping {role}.")
            continue

        chosen = devices[choice - 1]
        roles_cfg[role] = {
            "enabled": True,
            "device": chosen.device,
            "sku": chosen.sku,
            "ip": chosen.ip,
        }

    if not roles_cfg:
        print("No roles configured; skipping save.")
        return

    saved = save_config({"roles": roles_cfg}, config_path)
    print(f"\nSaved configuration to {saved}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Discover Govee LAN lights, check devStatus, and flash test colors."
    )
    parser.add_argument(
        "--ip",
        action="append",
        help="Test specific light IP address(es) directly instead of scanning.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=3.0,
        help="Seconds to wait for LAN discovery responses (default: 3.0).",
    )
    parser.add_argument(
        "--scan-only",
        action="store_true",
        help="Only discover devices and query devStatus; do not flash test colors.",
    )
    parser.add_argument(
        "--no-razer",
        action="store_true",
        help="Skip the Razer/DreamView sync test flash (only test basic colorwc).",
    )
    parser.add_argument(
        "--save-config",
        action="store_true",
        help="Interactively map discovered devices to roles and save lights_config.json.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to lights config file (default: {DEFAULT_CONFIG_PATH.name}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    devices: list[GoveeDevice] = []
    if args.ip:
        devices = [GoveeDevice(ip=ip, device="", sku="") for ip in args.ip]
    else:
        print(f"Scanning local network for Govee lights ({args.timeout:.1f}s)...")
        try:
            devices = discover_devices(timeout=args.timeout)
        except OSError as exc:
            print(f"Error opening UDP discovery socket (port 4002): {exc}", file=sys.stderr)
            print("Make sure no other Govee LAN tool is bound to UDP port 4002.", file=sys.stderr)
            return 1

    if not devices:
        print_troubleshooting_tips()
        print("Probing legacy hardcoded IPs with devStatus just in case multicast is blocked...")
        for role, cfg in DEFAULT_ROLE_CONFIGS.items():
            legacy_ip = cfg["ip"]
            try:
                status = query_device_status(legacy_ip, timeout=1.0)
            except OSError as exc:
                print(f"  {role:<10} ({legacy_ip}): error ({exc})")
                continue
            print(f"  {role:<10} ({legacy_ip}): {format_status(status)}")
        return 1

    print_devices_table(devices)

    for dev in devices:
        print(f"Checking {dev.ip} ({dev.sku or 'unknown SKU'}, ID: {dev.device or 'unknown'})...")
        try:
            status = query_device_status(dev.ip, timeout=2.0)
        except OSError as exc:
            print(f"  devStatus error: {exc}")
            status = None
        print(f"  devStatus: {format_status(status)}")

        if not args.scan_only:
            flash_test_colors(dev.ip, previous_status=status, test_razer=not args.no_razer)

    if args.save_config:
        interactive_save_config(devices, args.config)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
