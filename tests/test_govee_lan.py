"""Unit tests for Govee LAN protocol helpers, discovery parsing, and role resolution."""

import base64
import json
import tempfile
import unittest
from pathlib import Path

from diagnose_govee import format_status
from govee_lan import (
    GoveeDevice,
    calculate_xor_checksum,
    color_msg,
    color_wc_msg,
    create_dream_view_packet,
    disable_razer_msg,
    enable_razer_msg,
    load_config,
    parse_dev_status_response,
    parse_scan_response,
    resolve_role_devices,
    save_config,
    turn_msg,
)
from test_govee import construct_edge_pixels


class TestGoveeProtocol(unittest.TestCase):
    def test_dream_view_packet_and_checksum(self) -> None:
        colors = [255, 0, 128, 10, 20, 30]
        packet = create_dream_view_packet(colors)
        self.assertEqual(packet[:6], [0xBB, 0x00, 0x20, 0xB0, 0x01, 2])
        self.assertEqual(packet[6:-1], colors)
        self.assertEqual(packet[-1], calculate_xor_checksum(packet[:-1]))

    def test_dream_view_packet_rejects_invalid_inputs(self) -> None:
        with self.assertRaises(ValueError):
            create_dream_view_packet([])
        with self.assertRaises(ValueError):
            create_dream_view_packet([255, 0])
        with self.assertRaises(ValueError):
            create_dream_view_packet([256, 0, 0])
        with self.assertRaises(ValueError):
            create_dream_view_packet([0, 0, 0] * 256)

    def test_color_msg_encodes_base64_payload(self) -> None:
        packet = create_dream_view_packet([1, 2, 3])
        msg = json.loads(color_msg(packet).decode("utf-8"))
        self.assertEqual(msg["msg"]["cmd"], "razer")
        decoded = list(base64.b64decode(msg["msg"]["data"]["pt"]))
        self.assertEqual(decoded, packet)

    def test_razer_enable_disable_payloads(self) -> None:
        enable = json.loads(enable_razer_msg().decode("utf-8"))
        disable = json.loads(disable_razer_msg().decode("utf-8"))
        self.assertEqual(enable["msg"]["data"]["pt"], "uwABsQEK")
        self.assertEqual(disable["msg"]["data"]["pt"], "uwABsQAL")

    def test_basic_control_messages(self) -> None:
        on = json.loads(turn_msg(True).decode("utf-8"))
        off = json.loads(turn_msg(False).decode("utf-8"))
        self.assertEqual(on["msg"]["data"]["value"], 1)
        self.assertEqual(off["msg"]["data"]["value"], 0)

        color = json.loads(color_wc_msg(300, -5, 128).decode("utf-8"))
        self.assertEqual(color["msg"]["data"]["color"], {"r": 255, "g": 0, "b": 128})


class TestDiscoveryAndResolution(unittest.TestCase):
    def test_parse_scan_response(self) -> None:
        raw = json.dumps(
            {
                "msg": {
                    "cmd": "scan",
                    "data": {
                        "ip": "10.0.0.99",
                        "device": "AA:BB:CC:DD:EE:FF:00:11",
                        "sku": "H6056",
                        "wifiVersionSoft": "1.02.03",
                    },
                }
            }
        ).encode("utf-8")
        dev = parse_scan_response(raw, sender_ip="10.0.0.99")
        self.assertIsNotNone(dev)
        assert dev is not None
        self.assertEqual(dev.ip, "10.0.0.99")
        self.assertEqual(dev.device, "AA:BB:CC:DD:EE:FF:00:11")
        self.assertEqual(dev.sku, "H6056")

    def test_parse_dev_status_response(self) -> None:
        raw = json.dumps(
            {
                "msg": {
                    "cmd": "devStatus",
                    "data": {
                        "onOff": 1,
                        "brightness": 80,
                        "color": {"r": 10, "g": 20, "b": 30},
                        "colorTemInKelvin": 0,
                    },
                }
            }
        ).encode("utf-8")
        status = parse_dev_status_response(raw)
        self.assertIsNotNone(status)
        self.assertEqual(
            format_status(status),
            "power=ON, brightness=80%, color=RGB(10, 20, 30)",
        )

    def test_resolve_role_devices_tracks_dhcp_ip_change(self) -> None:
        role_configs = {
            "backlight": {
                "enabled": True,
                "device": "AA:BB:CC:DD:EE:FF:00:11",
                "sku": "H6056",
                "ip": "10.0.0.57",
            },
            "top_light": {
                "enabled": True,
                "sku": "H6008",
                "ip": "10.0.0.220",
            },
            "desk_light": {
                "enabled": False,
                "ip": "10.0.0.151",
            },
            "missing_light": {
                "enabled": True,
                "ip": "10.0.0.250",
            },
        }
        discovered = [
            GoveeDevice(ip="10.0.0.142", device="AA:BB:CC:DD:EE:FF:00:11", sku="H6056"),
            GoveeDevice(ip="10.0.0.188", device="11:22:33:44:55:66:77:88", sku="H6008"),
        ]

        resolved = resolve_role_devices(role_configs, discovered)
        self.assertEqual(resolved["backlight"][0], "10.0.0.142")
        self.assertIn("device ID", resolved["backlight"][1])
        self.assertEqual(resolved["top_light"][0], "10.0.0.188")
        self.assertIn("SKU", resolved["top_light"][1])
        self.assertIsNone(resolved["desk_light"][0])
        self.assertEqual(resolved["missing_light"][0], "10.0.0.250")
        self.assertIn("fallback", resolved["missing_light"][1])

    def test_save_and_load_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "lights_config.json"
            payload = {"roles": {"backlight": {"enabled": True, "device": "ABC", "ip": "10.0.0.5"}}}
            save_config(payload, path)
            self.assertEqual(load_config(path), payload)

    def test_ignores_non_dict_udp_json(self) -> None:
        for raw in (b"[]", b"123", b'"hello"', b"null"):
            self.assertIsNone(parse_scan_response(raw))
            self.assertIsNone(parse_dev_status_response(raw))

    def test_load_config_handles_malformed_or_non_dict_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad = Path(tmpdir) / "bad.json"
            bad.write_text("{not valid json", encoding="utf-8")
            self.assertIsNone(load_config(bad))

            arr = Path(tmpdir) / "array.json"
            arr.write_text("[]", encoding="utf-8")
            self.assertIsNone(load_config(arr))


class TestEdgePixelMapping(unittest.TestCase):
    def test_construct_edge_pixels_handles_rgba(self) -> None:
        # 3x3 grid of RGBA pixels
        pixels = {(x, y): (x * 10, y * 20, 50, 255) for x in range(3) for y in range(3)}
        colors = construct_edge_pixels(pixels, width=3, height=3)
        # 10 zones * 3 channels = 30 values
        self.assertEqual(len(colors), 30)
        # First zone is bottom-left (0, 2) -> (0, 40, 50)
        self.assertEqual(colors[:3], [0, 40, 50])


if __name__ == "__main__":
    unittest.main()
