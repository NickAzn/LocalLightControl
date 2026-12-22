"""Real-time Govee LAN ambient screen-sync with automatic device discovery."""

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
    calculate_xor_checksum,
    color_msg,
    create_dream_view_packet,
    disable_razer_msg,
    discover_devices,
    enable_razer_msg,
    load_config,
    resolve_role_devices,
)

x_len = 3
y_len = 3


def construct_edge_pixels(pixels: Any, width: int = x_len, height: int = y_len) -> list[int]:
    """Sample perimeter RGB values from a downsampled screen image."""
    colors: list[int] = []
    colors += list(pixels[0, height - 1])[:3]
    colors += list(pixels[0, 0])[:3]

    for x in range(0, width):
        colors += list(pixels[x, 0])[:3]

    colors += list(pixels[width - 1, 0])[:3]
    colors += list(pixels[width - 1, height - 1])[:3]

    for x in range(1, width + 1):
        colors += list(pixels[width - x, height - 1])[:3]

    return colors


def resolve_light_targets(
    config_path: Path = DEFAULT_CONFIG_PATH,
    use_discovery: bool = True,
    discovery_timeout: float = 3.0,
) -> dict[str, str | None]:
    """Load role config, run LAN discovery, and return active IPs per role."""
    loaded = load_config(config_path)
    roles = loaded.get("roles") if isinstance(loaded, dict) else None
    if isinstance(roles, dict) and roles:
        role_configs = roles
        print(f"Loaded light configuration from {config_path}")
    else:
        role_configs = DEFAULT_ROLE_CONFIGS
        print(
            f"No {config_path.name} found; using default fallback IPs. "
            "Run 'python diagnose_govee.py --save-config' to bind lights by stable device ID."
        )

    discovered = []
    if use_discovery:
        print(f"Discovering Govee lights on LAN ({discovery_timeout:.1f}s)...")
        try:
            discovered = discover_devices(timeout=discovery_timeout)
            print(f"Found {len(discovered)} Govee device(s) on LAN.")
        except OSError as exc:
            print(f"Warning: LAN discovery failed ({exc}); falling back to configured IPs.")

    resolved = resolve_role_devices(role_configs, discovered)
    targets: dict[str, str | None] = {}
    for role, (ip, reason) in resolved.items():
        targets[role] = ip
        print(f"  {role:<10} -> {ip or 'none':<16} ({reason})")

    if not loaded and discovered:
        print(
            "\nTip: Discovered devices above were not matched by device ID yet. "
            "Run 'python diagnose_govee.py --save-config' so IP changes are handled automatically."
        )

    return targets


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync local Govee lights to screen colors via the Govee LAN DreamView protocol."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to lights config file (default: {DEFAULT_CONFIG_PATH.name}).",
    )
    parser.add_argument(
        "--no-discover",
        action="store_true",
        help="Skip LAN multicast discovery and use configured/fallback IPs directly.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=3.0,
        help="LAN discovery timeout in seconds (default: 3.0).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=0.04,
        help="Seconds between screen capture frames (default: 0.04, ~25 FPS).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    try:
        from PIL import ImageGrab
    except ImportError:
        print(
            "Error: Pillow is required for screen capture. Install it with: pip install pillow",
            file=sys.stderr,
        )
        return 1

    targets = resolve_light_targets(
        config_path=args.config,
        use_discovery=not args.no_discover,
        discovery_timeout=args.timeout,
    )
    backlight_ip = targets.get("backlight")
    top_light_ip = targets.get("top_light")
    desk_light_ip = targets.get("desk_light")
    active_ips = list(dict.fromkeys(ip for ip in (backlight_ip, top_light_ip, desk_light_ip) if ip))
    if not active_ips:
        print("No active lights configured or discovered. Exiting.", file=sys.stderr)
        return 1

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for ip in active_ips:
            sock.sendto(enable_razer_msg(), (ip, CONTROL_PORT))

        print("\nSync started. Press Ctrl+C to stop and disable Razer/DreamView mode.")
        previous_top_color = [255, 255, 255]
        warned_black_frame = False

        while True:
            time.sleep(args.interval)
            screenshot = ImageGrab.grab()
            screenshot = screenshot.resize([x_len, y_len], reducing_gap=8)
            pixels = screenshot.load()
            colors = construct_edge_pixels(pixels, width=x_len, height=y_len)

            if not warned_black_frame and all(c == 0 for c in colors):
                print(
                    "Warning: Screen capture returned all-black pixels "
                    "(this can happen with DRM content, HDR, or Wayland)."
                )
                warned_black_frame = True

            color_packet = create_dream_view_packet(colors)
            top_pixel = list(pixels[x_len // 2, 0])[:3]
            top_color = [c // 2 for c in top_pixel]
            new_top_color = [(top_color[i] + previous_top_color[i]) // 2 for i in range(3)]
            top_color_packet = create_dream_view_packet(new_top_color)
            previous_top_color = top_color

            if desk_light_ip:
                sock.sendto(color_msg(color_packet), (desk_light_ip, CONTROL_PORT))
            if backlight_ip:
                sock.sendto(color_msg(color_packet), (backlight_ip, CONTROL_PORT))
            if top_light_ip:
                sock.sendto(color_msg(top_color_packet), (top_light_ip, CONTROL_PORT))
    except KeyboardInterrupt:
        print("\nStopping sync...")
    finally:
        for ip in active_ips:
            try:
                sock.sendto(disable_razer_msg(), (ip, CONTROL_PORT))
            except OSError:
                pass
        sock.close()

    return 0


__all__ = [
    "calculate_xor_checksum",
    "color_msg",
    "construct_edge_pixels",
    "create_dream_view_packet",
    "disable_razer_msg",
    "enable_razer_msg",
    "resolve_light_targets",
]

if __name__ == "__main__":
    raise SystemExit(main())
