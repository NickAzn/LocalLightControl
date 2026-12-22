"""Govee LAN API utilities for device discovery, status queries, and DreamView sync."""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import socket
import time
from typing import Any

MULTICAST_GROUP = "239.255.255.250"
SCAN_PORT = 4001
LISTEN_PORT = 4002
CONTROL_PORT = 4003

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "lights_config.json"

DEFAULT_ROLE_CONFIGS: dict[str, dict[str, Any]] = {
    "backlight": {"enabled": True, "ip": "10.0.0.57"},
    "top_light": {"enabled": True, "ip": "10.0.0.220"},
    "desk_light": {"enabled": False, "ip": "10.0.0.151"},
}


@dataclass
class GoveeDevice:
    """Represents a Govee device discovered via the LAN API."""

    ip: str
    device: str
    sku: str = ""
    ble_version_hard: str = ""
    ble_version_soft: str = ""
    wifi_version_hard: str = ""
    wifi_version_soft: str = ""

    @classmethod
    def from_scan_data(cls, data: dict[str, Any], fallback_ip: str = "") -> "GoveeDevice":
        return cls(
            ip=str(data.get("ip") or fallback_ip),
            device=str(data.get("device") or ""),
            sku=str(data.get("sku") or ""),
            ble_version_hard=str(data.get("bleVersionHard") or ""),
            ble_version_soft=str(data.get("bleVersionSoft") or ""),
            wifi_version_hard=str(data.get("wifiVersionHard") or ""),
            wifi_version_soft=str(data.get("wifiVersionSoft") or ""),
        )

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def calculate_xor_checksum(packet: list[int]) -> int:
    """Calculate the trailing XOR checksum byte for a DreamView/Razer packet."""
    checksum = 0
    for byte in packet:
        checksum ^= byte
    return checksum


def create_dream_view_packet(colors: list[int]) -> list[int]:
    """Build a Govee DreamView/Razer binary color packet from flat RGB values."""
    if not colors or len(colors) % 3 != 0:
        raise ValueError(f"Expected non-empty RGB values in multiples of 3, got {len(colors)}")
    zone_count = len(colors) // 3
    if zone_count > 255:
        raise ValueError(f"At most 255 color zones are supported, got {zone_count}")
    if any(not isinstance(c, int) or not (0 <= c <= 255) for c in colors):
        raise ValueError("All RGB channel values must be integers in 0..255")
    header = [0xBB, 0x00, 0x20, 0xB0, 0x01, zone_count]
    full_packet = header + colors
    full_packet.append(calculate_xor_checksum(full_packet))
    return full_packet


def color_msg(packet: list[int]) -> bytes:
    """Wrap a DreamView binary packet into a Govee LAN `razer` JSON payload."""
    return json.dumps(
        {
            "msg": {
                "cmd": "razer",
                "data": {
                    "pt": base64.b64encode(bytearray(packet)).decode("ascii"),
                },
            }
        }
    ).encode("utf-8")


def enable_razer_msg() -> bytes:
    """Return the Govee LAN payload that enables Razer/DreamView sync mode."""
    return json.dumps(
        {
            "msg": {
                "cmd": "razer",
                "data": {
                    "pt": "uwABsQEK",
                },
            }
        }
    ).encode("utf-8")


def disable_razer_msg() -> bytes:
    """Return the Govee LAN payload that disables Razer/DreamView sync mode."""
    return json.dumps(
        {
            "msg": {
                "cmd": "razer",
                "data": {
                    "pt": "uwABsQAL",
                },
            }
        }
    ).encode("utf-8")


def scan_msg() -> bytes:
    """Return the Govee LAN multicast discovery payload."""
    return json.dumps(
        {
            "msg": {
                "cmd": "scan",
                "data": {
                    "account_topic": "reserve",
                },
            }
        }
    ).encode("utf-8")


def dev_status_msg() -> bytes:
    """Return the Govee LAN device status query payload."""
    return json.dumps(
        {
            "msg": {
                "cmd": "devStatus",
                "data": {},
            }
        }
    ).encode("utf-8")


def turn_msg(on: bool) -> bytes:
    """Return the Govee LAN power on/off payload."""
    return json.dumps(
        {
            "msg": {
                "cmd": "turn",
                "data": {
                    "value": 1 if on else 0,
                },
            }
        }
    ).encode("utf-8")


def brightness_msg(value: int) -> bytes:
    """Return the Govee LAN brightness payload (1-100)."""
    clamped = max(1, min(100, int(value)))
    return json.dumps(
        {
            "msg": {
                "cmd": "brightness",
                "data": {
                    "value": clamped,
                },
            }
        }
    ).encode("utf-8")


def color_wc_msg(r: int, g: int, b: int, color_temp_kelvin: int = 0) -> bytes:
    """Return the Govee LAN solid RGB / color temperature payload."""
    return json.dumps(
        {
            "msg": {
                "cmd": "colorwc",
                "data": {
                    "color": {
                        "r": max(0, min(255, int(r))),
                        "g": max(0, min(255, int(g))),
                        "b": max(0, min(255, int(b))),
                    },
                    "colorTemInKelvin": int(color_temp_kelvin),
                },
            }
        }
    ).encode("utf-8")


def _create_listen_socket(port: int = LISTEN_PORT, timeout: float = 0.25) -> socket.socket:
    """Create a UDP socket bound to the Govee response port (4002)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    sock.bind(("", port))
    sock.settimeout(timeout)
    return sock


def parse_scan_response(payload: bytes, sender_ip: str = "") -> GoveeDevice | None:
    """Parse a raw UDP packet from port 4002 as a Govee scan response."""
    try:
        parsed = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    msg = parsed.get("msg")
    if not isinstance(msg, dict) or msg.get("cmd") != "scan":
        return None
    data = msg.get("data")
    if not isinstance(data, dict):
        return None
    device = GoveeDevice.from_scan_data(data, fallback_ip=sender_ip)
    if not device.ip:
        return None
    return device


def parse_dev_status_response(payload: bytes) -> dict[str, Any] | None:
    """Parse a raw UDP packet from port 4002 as a Govee devStatus response."""
    try:
        parsed = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    msg = parsed.get("msg")
    if not isinstance(msg, dict) or msg.get("cmd") != "devStatus":
        return None
    data = msg.get("data")
    return data if isinstance(data, dict) else None


def discover_devices(timeout: float = 3.0, retries: int = 3) -> list[GoveeDevice]:
    """Broadcast a Govee LAN scan and return all unique responding devices."""
    devices_by_key: dict[str, GoveeDevice] = {}
    payload = scan_msg()

    with _create_listen_socket(LISTEN_PORT, timeout=0.2) as listen_sock, socket.socket(
        socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP
    ) as send_sock:
        send_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)

        deadline = time.monotonic() + timeout
        retry_interval = timeout / max(1, retries)
        next_send = 0.0
        sends_done = 0

        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            if sends_done < retries and now >= next_send:
                send_sock.sendto(payload, (MULTICAST_GROUP, SCAN_PORT))
                sends_done += 1
                next_send = now + retry_interval

            try:
                raw, addr = listen_sock.recvfrom(4096)
            except socket.timeout:
                continue

            device = parse_scan_response(raw, sender_ip=addr[0])
            if device is not None:
                key = device.device or device.ip
                devices_by_key[key] = device

    return sorted(devices_by_key.values(), key=lambda d: (d.sku, d.ip))


def query_device_status(ip: str, timeout: float = 2.0) -> dict[str, Any] | None:
    """Query a single Govee device's current status via UDP 4003 -> 4002."""
    with _create_listen_socket(LISTEN_PORT, timeout=0.25) as listen_sock, socket.socket(
        socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP
    ) as send_sock:
        send_sock.sendto(dev_status_msg(), (ip, CONTROL_PORT))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                raw, addr = listen_sock.recvfrom(4096)
            except socket.timeout:
                continue
            if addr[0] != ip:
                continue
            status = parse_dev_status_response(raw)
            if status is not None:
                return status
    return None


def load_config(path: Path | str = DEFAULT_CONFIG_PATH) -> dict[str, Any] | None:
    """Load a lights_config.json file if it exists and is a valid JSON object."""
    config_path = Path(path)
    if not config_path.exists():
        return None
    try:
        with config_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def save_config(config: dict[str, Any], path: Path | str = DEFAULT_CONFIG_PATH) -> Path:
    """Save a lights_config.json file."""
    config_path = Path(path)
    with config_path.open("w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)
        f.write("\n")
    return config_path


def resolve_role_devices(
    role_configs: dict[str, dict[str, Any]],
    discovered: list[GoveeDevice],
) -> dict[str, tuple[str | None, str]]:
    """Resolve each logical light role to an active IP address.

    Matching priority for each enabled role:
      1. Exact match on `device` ID (stable across DHCP IP changes)
      2. Unique match on `sku` model
      3. Configured fallback `ip` (marked as fallback if not seen in discovery)

    Returns a mapping of role -> (resolved_ip_or_None, resolution_reason).
    """
    by_device_id = {d.device.lower(): d for d in discovered if d.device}
    by_ip = {d.ip: d for d in discovered if d.ip}
    by_sku: dict[str, list[GoveeDevice]] = {}
    for d in discovered:
        if d.sku:
            by_sku.setdefault(d.sku.lower(), []).append(d)

    resolved: dict[str, tuple[str | None, str]] = {}
    for role, cfg in role_configs.items():
        if not isinstance(cfg, dict):
            continue
        if not cfg.get("enabled", True):
            resolved[role] = (None, "disabled")
            continue

        device_id = str(cfg.get("device") or "").strip()
        sku = str(cfg.get("sku") or "").strip()
        fallback_ip = str(cfg.get("ip") or "").strip()

        if device_id and device_id.lower() in by_device_id:
            dev = by_device_id[device_id.lower()]
            resolved[role] = (dev.ip, f"discovered by device ID ({dev.device}, {dev.sku or 'unknown SKU'})")
            continue

        if sku and sku.lower() in by_sku and len(by_sku[sku.lower()]) == 1:
            dev = by_sku[sku.lower()][0]
            resolved[role] = (dev.ip, f"discovered by SKU ({dev.sku})")
            continue

        if fallback_ip:
            if fallback_ip in by_ip:
                dev = by_ip[fallback_ip]
                resolved[role] = (dev.ip, f"confirmed at configured IP ({dev.sku or 'unknown SKU'})")
            else:
                resolved[role] = (fallback_ip, "fallback IP (not seen in LAN scan)")
            continue

        resolved[role] = (None, "not found in LAN scan and no fallback IP configured")

    return resolved
