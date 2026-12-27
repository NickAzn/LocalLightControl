"""Unit tests for screen_capture backends and test_govee CLI options."""

import unittest

from screen_capture import (
    CaptureBackendError,
    create_capturer,
    downsample_bgra_to_grid,
    extract_rgb_grid_from_buffer,
    is_wayland_session,
    select_backend_order,
)
from test_govee import construct_edge_pixels, parse_args


class _FakeCapturer:
    def __init__(self, name: str, width: int, height: int) -> None:
        self.name = name
        self.width = width
        self.height = height
        self.closed = False

    def grab(self) -> dict[tuple[int, int], tuple[int, int, int]]:
        return {(x, y): (10, 20, 30) for y in range(self.height) for x in range(self.width)}

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> "_FakeCapturer":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


class TestBackendSelection(unittest.TestCase):
    def test_is_wayland_session(self) -> None:
        self.assertTrue(is_wayland_session({"XDG_SESSION_TYPE": "wayland"}))
        self.assertTrue(is_wayland_session({"WAYLAND_DISPLAY": "wayland-0"}))
        self.assertFalse(is_wayland_session({"XDG_SESSION_TYPE": "x11", "WAYLAND_DISPLAY": "wayland-0"}))
        self.assertFalse(is_wayland_session({}))

    def test_select_backend_order_prefers_pipewire_on_linux_wayland(self) -> None:
        order = select_backend_order(
            preferred="auto",
            platform="linux",
            env={"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"},
        )
        self.assertEqual(order, ["pipewire", "pillow"])

    def test_select_backend_order_prefers_mss_on_x11_and_windows(self) -> None:
        self.assertEqual(
            select_backend_order(preferred="auto", platform="linux", env={"XDG_SESSION_TYPE": "x11"}),
            ["mss", "pillow"],
        )
        self.assertEqual(
            select_backend_order(preferred="auto", platform="win32", env={}),
            ["mss", "pillow"],
        )

    def test_select_backend_order_explicit_and_invalid(self) -> None:
        self.assertEqual(select_backend_order(preferred="pipewire"), ["pipewire"])
        self.assertEqual(select_backend_order(preferred="mss"), ["mss"])
        self.assertEqual(select_backend_order(preferred="pillow"), ["pillow"])
        with self.assertRaises(ValueError):
            select_backend_order(preferred="unknown")

    def test_create_capturer_falls_back_on_error(self) -> None:
        logs: list[str] = []

        def failing_pipewire(w: int, h: int) -> _FakeCapturer:
            raise CaptureBackendError("no gi")

        capturer = create_capturer(
            width=3,
            height=3,
            preferred="auto",
            platform="linux",
            env={"XDG_SESSION_TYPE": "wayland"},
            factories={
                "pipewire": failing_pipewire,
                "mss": lambda w, h: _FakeCapturer("mss", w, h),
                "pillow": lambda w, h: _FakeCapturer("pillow", w, h),
            },
            log=logs.append,
        )
        self.assertEqual(capturer.name, "pillow")
        self.assertEqual(len(logs), 1)
        self.assertIn("pipewire", logs[0])

    def test_create_capturer_raises_when_all_fail(self) -> None:
        def fail(w: int, h: int) -> _FakeCapturer:
            raise CaptureBackendError("unavailable")

        with self.assertRaises(CaptureBackendError):
            create_capturer(
                preferred="auto",
                platform="linux",
                env={"XDG_SESSION_TYPE": "wayland"},
                factories={"pipewire": fail, "mss": fail, "pillow": fail},
                log=lambda _msg: None,
            )


class TestDownsamplingAndBuffers(unittest.TestCase):
    def test_downsample_bgra_to_grid_maps_cell_colors(self) -> None:
        # 6x6 image divided into a 3x3 grid of 2x2 cells.
        width, height = 6, 6
        buf = bytearray(width * height * 4)
        for y in range(height):
            for x in range(width):
                gx, gy = x // 2, y // 2
                r, g, b = gx * 100, gy * 100, (gx + gy) * 40
                idx = (y * width + x) * 4
                buf[idx] = b
                buf[idx + 1] = g
                buf[idx + 2] = r
                buf[idx + 3] = 255

        grid = downsample_bgra_to_grid(buf, src_width=6, src_height=6, grid_width=3, grid_height=3, samples_per_axis=2)
        self.assertEqual(grid[(0, 0)], (0, 0, 0))
        self.assertEqual(grid[(2, 0)], (200, 0, 80))
        self.assertEqual(grid[(1, 2)], (100, 200, 120))
        # Output grid works directly with construct_edge_pixels
        colors = construct_edge_pixels(grid, width=3, height=3)
        self.assertEqual(len(colors), 30)
        self.assertEqual(colors[:3], list(grid[(0, 2)]))

    def test_downsample_bgra_rejects_short_buffer(self) -> None:
        with self.assertRaises(ValueError):
            downsample_bgra_to_grid(b"\x00" * 8, src_width=4, src_height=4)

    def test_extract_rgb_grid_handles_padded_stride(self) -> None:
        # 3x2 RGB with 12-byte padded rows (9 data bytes + 3 padding bytes)
        stride = 12
        buf = bytearray(stride * 2)
        # Row 0: (1,2,3), (4,5,6), (7,8,9)
        buf[0:9] = bytes([1, 2, 3, 4, 5, 6, 7, 8, 9])
        # Row 1: (10,11,12), (13,14,15), (16,17,18)
        buf[stride : stride + 9] = bytes([10, 11, 12, 13, 14, 15, 16, 17, 18])

        grid = extract_rgb_grid_from_buffer(buf, width=3, height=2, stride=stride, bytes_per_pixel=3, bgr=False)
        self.assertEqual(grid[(0, 0)], (1, 2, 3))
        self.assertEqual(grid[(2, 0)], (7, 8, 9))
        self.assertEqual(grid[(0, 1)], (10, 11, 12))
        self.assertEqual(grid[(2, 1)], (16, 17, 18))

    def test_extract_rgb_grid_rgba(self) -> None:
        # 2x1 RGBA
        buf = bytes([255, 0, 128, 255, 10, 20, 30, 255])
        grid = extract_rgb_grid_from_buffer(buf, width=2, height=1, bytes_per_pixel=4, bgr=False)
        self.assertEqual(grid[(0, 0)], (255, 0, 128))
        self.assertEqual(grid[(1, 0)], (10, 20, 30))


class TestCliArgs(unittest.TestCase):
    def test_parse_args_supports_backend_and_show_fps(self) -> None:
        args = parse_args(["--backend", "pipewire", "--show-fps", "--interval", "0.033"])
        self.assertEqual(args.backend, "pipewire")
        self.assertTrue(args.show_fps)
        self.assertAlmostEqual(args.interval, 0.033)

    def test_parse_args_defaults(self) -> None:
        args = parse_args([])
        self.assertEqual(args.backend, "auto")
        self.assertFalse(args.show_fps)


if __name__ == "__main__":
    unittest.main()
