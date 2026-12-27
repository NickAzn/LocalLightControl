"""Fast screen-capture backends optimized for Linux/Wayland (Bazzite/KDE), X11, and desktop OSes."""

from __future__ import annotations

import os
from pathlib import Path
import random
import sys
from typing import Any, Callable, Protocol, Sequence

DEFAULT_RESTORE_TOKEN_PATH = (
    Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    / "locallightcontrol"
    / "portal_restore_token"
)

PixelGrid = dict[tuple[int, int], tuple[int, int, int]]

BACKEND_CHOICES = ("auto", "pipewire", "mss", "pillow")


class ScreenCapturer(Protocol):
    """Protocol implemented by all screen-capture backends."""

    name: str

    def grab(self) -> PixelGrid:
        """Capture the current screen and return a downsampled RGB pixel grid."""

    def close(self) -> None:
        """Release any underlying capture resources."""

    def __enter__(self) -> "ScreenCapturer":
        ...

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        ...


class CaptureBackendError(RuntimeError):
    """Raised when a capture backend cannot be initialized or used."""


def is_wayland_session(env: dict[str, str] | None = None) -> bool:
    """Return True if the current environment appears to be a Wayland session."""
    mapping = env if env is not None else os.environ
    session_type = (mapping.get("XDG_SESSION_TYPE") or "").strip().lower()
    if session_type == "wayland":
        return True
    if session_type == "x11":
        return False
    return bool(mapping.get("WAYLAND_DISPLAY"))


def select_backend_order(
    preferred: str = "auto",
    platform: str | None = None,
    env: dict[str, str] | None = None,
) -> list[str]:
    """Return the ordered list of capture backends to try for this environment."""
    choice = (preferred or "auto").strip().lower()
    if choice not in BACKEND_CHOICES:
        raise ValueError(f"Unknown backend {preferred!r}; expected one of {', '.join(BACKEND_CHOICES)}")
    if choice != "auto":
        return [choice]

    plat = platform if platform is not None else sys.platform
    if plat.startswith("linux") and is_wayland_session(env):
        # On KDE Plasma / Bazzite Wayland, XDG Desktop Portal + PipeWire is native
        # and avoids spawning Spectacle subprocesses or disk I/O per frame.
        # mss on Wayland only sees XWayland windows (often black for native games).
        return ["pipewire", "pillow"]
    return ["mss", "pillow"]


def downsample_bgra_to_grid(
    buffer: bytes | bytearray | memoryview,
    src_width: int,
    src_height: int,
    grid_width: int = 3,
    grid_height: int = 3,
    samples_per_axis: int = 8,
    stride: int | None = None,
) -> PixelGrid:
    """Downsample a raw BGRA frame buffer to a small RGB grid without PIL resize overhead.

    Samples an evenly spaced ``samples_per_axis x samples_per_axis`` sub-grid inside
    each cell and averages the RGB channels. For a 3x3 grid with 8 samples per axis
    this reads only 576 pixels total even on a 4K display.
    """
    if src_width <= 0 or src_height <= 0:
        raise ValueError(f"Invalid source dimensions: {src_width}x{src_height}")
    if grid_width <= 0 or grid_height <= 0:
        raise ValueError(f"Invalid grid dimensions: {grid_width}x{grid_height}")

    row_stride = stride if stride is not None else src_width * 4
    min_expected = row_stride * (src_height - 1) + src_width * 4
    if len(buffer) < min_expected:
        raise ValueError(
            f"Buffer too small for {src_width}x{src_height} BGRA (stride={row_stride}): "
            f"got {len(buffer)}, need at least {min_expected}"
        )

    sub = max(1, samples_per_axis)
    grid: PixelGrid = {}
    cell_w = src_width / grid_width
    cell_h = src_height / grid_height
    count = sub * sub

    for gy in range(grid_height):
        y0 = gy * cell_h
        y_indices = [
            min(src_height - 1, int(y0 + (sy + 0.5) * cell_h / sub))
            for sy in range(sub)
        ]
        row_offsets = [y * row_stride for y in y_indices]

        for gx in range(grid_width):
            x0 = gx * cell_w
            x_byte_offsets = [
                min(src_width - 1, int(x0 + (sx + 0.5) * cell_w / sub)) * 4
                for sx in range(sub)
            ]

            r_sum = 0
            g_sum = 0
            b_sum = 0
            for roff in row_offsets:
                for xoff in x_byte_offsets:
                    idx = roff + xoff
                    b_sum += buffer[idx]
                    g_sum += buffer[idx + 1]
                    r_sum += buffer[idx + 2]

            grid[(gx, gy)] = (r_sum // count, g_sum // count, b_sum // count)

    return grid


def extract_rgb_grid_from_buffer(
    buffer: bytes | bytearray | memoryview,
    width: int,
    height: int,
    stride: int | None = None,
    bytes_per_pixel: int = 4,
    bgr: bool = False,
) -> PixelGrid:
    """Convert an already-downsampled raw RGB/RGBA/BGR/BGRA buffer into a PixelGrid."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid grid dimensions: {width}x{height}")
    if bytes_per_pixel not in (3, 4):
        raise ValueError(f"Unsupported bytes_per_pixel: {bytes_per_pixel}")

    row_stride = stride if stride is not None else len(buffer) // height
    min_row_bytes = width * bytes_per_pixel
    if row_stride < min_row_bytes:
        raise ValueError(
            f"Row stride {row_stride} is smaller than width * bytes_per_pixel ({min_row_bytes})"
        )
    min_total = row_stride * (height - 1) + min_row_bytes
    if len(buffer) < min_total:
        raise ValueError(f"Buffer too small: got {len(buffer)}, need at least {min_total}")

    grid: PixelGrid = {}
    for y in range(height):
        row_off = y * row_stride
        for x in range(width):
            idx = row_off + x * bytes_per_pixel
            if bgr:
                grid[(x, y)] = (buffer[idx + 2], buffer[idx + 1], buffer[idx])
            else:
                grid[(x, y)] = (buffer[idx], buffer[idx + 1], buffer[idx + 2])
    return grid


def area_average_to_grid(
    buffer: bytes | bytearray | memoryview,
    src_width: int,
    src_height: int,
    grid_width: int = 3,
    grid_height: int = 3,
    stride: int | None = None,
    bytes_per_pixel: int = 4,
    bgr: bool = False,
) -> PixelGrid:
    """Average every pixel within each grid cell from an intermediate raw buffer.

    Used by PipeWirePortalCapturer to avoid the spatial aliasing flicker caused by
    GStreamer videoscale jumping directly from 1080p/4K down to 3x3 with bilinear
    interpolation.
    """
    if src_width <= 0 or src_height <= 0:
        raise ValueError(f"Invalid source dimensions: {src_width}x{src_height}")
    if grid_width <= 0 or grid_height <= 0:
        raise ValueError(f"Invalid grid dimensions: {grid_width}x{grid_height}")
    if bytes_per_pixel not in (3, 4):
        raise ValueError(f"Unsupported bytes_per_pixel: {bytes_per_pixel}")

    row_stride = stride if stride is not None else len(buffer) // src_height
    min_row_bytes = src_width * bytes_per_pixel
    if row_stride < min_row_bytes:
        raise ValueError(
            f"Row stride {row_stride} is smaller than width * bytes_per_pixel ({min_row_bytes})"
        )
    min_total = row_stride * (src_height - 1) + min_row_bytes
    if len(buffer) < min_total:
        raise ValueError(f"Buffer too small: got {len(buffer)}, need at least {min_total}")

    grid: PixelGrid = {}
    for gy in range(grid_height):
        y_start = (gy * src_height) // grid_height
        y_end = max(y_start + 1, ((gy + 1) * src_height) // grid_height)
        for gx in range(grid_width):
            x_start = (gx * src_width) // grid_width
            x_end = max(x_start + 1, ((gx + 1) * src_width) // grid_width)

            r_sum = 0
            g_sum = 0
            b_sum = 0
            count = 0
            for y in range(y_start, y_end):
                row_off = y * row_stride
                for x in range(x_start, x_end):
                    idx = row_off + x * bytes_per_pixel
                    if bgr:
                        b_sum += buffer[idx]
                        g_sum += buffer[idx + 1]
                        r_sum += buffer[idx + 2]
                    else:
                        r_sum += buffer[idx]
                        g_sum += buffer[idx + 1]
                        b_sum += buffer[idx + 2]
                    count += 1

            grid[(gx, gy)] = (r_sum // count, g_sum // count, b_sum // count)

    return grid


def _load_restore_token(path: Path) -> str | None:
    try:
        token = path.read_text(encoding="utf-8").strip()
        return token or None
    except OSError:
        return None


def _save_restore_token(path: Path, token: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token.strip() + "\n", encoding="utf-8")
    except OSError:
        pass


class PillowCapturer:
    """Fallback capturer using Pillow's ImageGrab with fast downsampling."""

    name = "pillow"

    def __init__(self, width: int = 3, height: int = 3) -> None:
        try:
            from PIL import Image, ImageGrab
        except ImportError as exc:
            raise CaptureBackendError(
                "Pillow is not installed. Install it with: pip install pillow"
            ) from exc

        self.width = width
        self.height = height
        self._image_grab = ImageGrab
        self._resample = (
            Image.Resampling.BICUBIC if hasattr(Image, "Resampling") else Image.BICUBIC
        )

    def grab(self) -> PixelGrid:
        screenshot = self._image_grab.grab()
        small = screenshot.resize((self.width, self.height), resample=self._resample, reducing_gap=8)
        pixels = small.load()
        return {
            (x, y): (int(pixels[x, y][0]), int(pixels[x, y][1]), int(pixels[x, y][2]))
            for y in range(self.height)
            for x in range(self.width)
        }

    def close(self) -> None:
        pass

    def __enter__(self) -> "PillowCapturer":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class MssCapturer:
    """Fast in-memory screen capturer using mss + direct strided BGRA downsampling."""

    name = "mss"

    def __init__(
        self,
        width: int = 3,
        height: int = 3,
        monitor_index: int = 1,
        samples_per_axis: int = 8,
    ) -> None:
        try:
            import mss
        except ImportError as exc:
            raise CaptureBackendError(
                "mss is not installed. Install it with: pip install mss"
            ) from exc

        self.width = width
        self.height = height
        self.samples_per_axis = samples_per_axis
        try:
            self._sct = mss.mss()
            monitors = self._sct.monitors
            idx = monitor_index if 0 <= monitor_index < len(monitors) else 0
            self._monitor = monitors[idx]
        except Exception as exc:
            raise CaptureBackendError(f"Failed to initialize mss capture: {exc}") from exc

    def grab(self) -> PixelGrid:
        frame = self._sct.grab(self._monitor)
        return downsample_bgra_to_grid(
            frame.raw,
            src_width=frame.width,
            src_height=frame.height,
            grid_width=self.width,
            grid_height=self.height,
            samples_per_axis=self.samples_per_axis,
        )

    def close(self) -> None:
        try:
            self._sct.close()
        except Exception:
            pass

    def __enter__(self) -> "MssCapturer":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class PipeWirePortalCapturer:
    """Native Wayland capturer using XDG Desktop Portal ScreenCast + GStreamer pipewiresrc.

    Designed for Bazzite / KDE Plasma Wayland where Pillow ImageGrab spawns a slow
    Spectacle subprocess on every frame. Uses system PyGObject (gi) and GStreamer
    PipeWire plugins so no extra pip packages are required on Fedora/Bazzite.
    """

    name = "pipewire"

    def __init__(
        self,
        width: int = 3,
        height: int = 3,
        restore_token_path: Path | None = DEFAULT_RESTORE_TOKEN_PATH,
        portal_timeout_s: float = 60.0,
        first_frame_timeout_s: float = 3.0,
    ) -> None:
        try:
            import gi

            gi.require_version("Gst", "1.0")
            from gi.repository import Gio, GLib, Gst
        except (ImportError, ValueError) as exc:
            raise CaptureBackendError(
                "PyGObject/GStreamer not available "
                "(on Bazzite/Fedora, run with system Python or a venv with --system-site-packages "
                "and ensure python3-gobject and pipewire-gstreamer are installed)."
            ) from exc

        Gst.init(None)
        if Gst.ElementFactory.find("pipewiresrc") is None:
            raise CaptureBackendError(
                "GStreamer 'pipewiresrc' element not found (install pipewire-gstreamer)."
            )

        self.width = width
        self.height = height
        self._restore_token_path = restore_token_path
        self._portal_timeout_s = portal_timeout_s
        self._first_frame_timeout_ns = int(first_frame_timeout_s * 1_000_000_000)

        self._Gio = Gio
        self._GLib = GLib
        self._Gst = Gst
        self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._sender_token = self._bus.get_unique_name()[1:].replace(".", "_")
        self._session_handle: str | None = None
        self._pw_fd: int | None = None
        self._pipeline: Any = None
        self._appsink: Any = None
        self._last_grid: PixelGrid = {(x, y): (0, 0, 0) for y in range(height) for x in range(width)}
        self._got_first_frame = False

        try:
            node_id, fd = self._negotiate_portal_stream()
            self._pw_fd = fd
            self._start_pipeline(node_id, fd)
        except Exception:
            self.close()
            raise

    def _portal_call(
        self,
        method: str,
        args: Any,
        expected_handle_token: str,
    ) -> dict[str, Any]:
        Gio = self._Gio
        GLib = self._GLib

        request_path = f"/org/freedesktop/portal/desktop/request/{self._sender_token}/{expected_handle_token}"
        loop = GLib.MainLoop()
        outcome: dict[str, Any] = {}

        def on_response(
            _connection: Any,
            _sender: str,
            _object_path: str,
            _interface_name: str,
            _signal_name: str,
            parameters: Any,
        ) -> None:
            code, results = parameters.unpack()
            outcome["code"] = code
            outcome["results"] = results
            loop.quit()

        def on_timeout() -> bool:
            outcome["timeout"] = True
            loop.quit()
            return False

        sub_id = self._bus.signal_subscribe(
            "org.freedesktop.portal.Desktop",
            "org.freedesktop.portal.Request",
            "Response",
            request_path,
            None,
            Gio.DBusSignalFlags.NO_MATCH_RULE,
            on_response,
        )
        timer_id = GLib.timeout_add_seconds(int(max(1, self._portal_timeout_s)), on_timeout)
        try:
            self._bus.call_sync(
                "org.freedesktop.portal.Desktop",
                "/org/freedesktop/portal/desktop",
                "org.freedesktop.portal.ScreenCast",
                method,
                args,
                None,
                Gio.DBusCallFlags.NONE,
                -1,
                None,
            )
            loop.run()
        finally:
            GLib.source_remove(timer_id)
            self._bus.signal_unsubscribe(sub_id)

        if outcome.get("timeout"):
            raise CaptureBackendError(f"XDG ScreenCast portal {method} timed out.")
        code = outcome.get("code", -1)
        if code != 0:
            raise CaptureBackendError(
                f"XDG ScreenCast portal {method} was cancelled or failed (code={code})."
            )
        return dict(outcome.get("results") or {})

    def _negotiate_portal_stream(self) -> tuple[int, int]:
        Gio = self._Gio
        GLib = self._GLib
        nonce = random.randint(100_000, 999_999)

        # 1. CreateSession
        create_token = f"llc_create_{nonce}"
        session_token = f"llc_session_{nonce}"
        create_results = self._portal_call(
            "CreateSession",
            GLib.Variant(
                "(a{sv})",
                (
                    {
                        "handle_token": GLib.Variant("s", create_token),
                        "session_handle_token": GLib.Variant("s", session_token),
                    },
                ),
            ),
            create_token,
        )
        session_handle = create_results.get("session_handle")
        if not session_handle:
            raise CaptureBackendError("ScreenCast portal did not return a session_handle.")
        self._session_handle = str(session_handle)

        # 2. SelectSources (monitor, hidden cursor, persistent restore token)
        select_token = f"llc_select_{nonce}"
        select_opts: dict[str, Any] = {
            "handle_token": GLib.Variant("s", select_token),
            "types": GLib.Variant("u", 1),  # 1 = MONITOR
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", 1),  # 1 = Hidden
            "persist_mode": GLib.Variant("u", 2),  # 2 = Persistent
        }
        if self._restore_token_path is not None:
            saved_token = _load_restore_token(self._restore_token_path)
            if saved_token:
                select_opts["restore_token"] = GLib.Variant("s", saved_token)

        self._portal_call(
            "SelectSources",
            GLib.Variant("(oa{sv})", (self._session_handle, select_opts)),
            select_token,
        )

        # 3. Start (may show KDE screen-share permission prompt the first time)
        start_token = f"llc_start_{nonce}"
        start_results = self._portal_call(
            "Start",
            GLib.Variant(
                "(osa{sv})",
                (
                    self._session_handle,
                    "",
                    {"handle_token": GLib.Variant("s", start_token)},
                ),
            ),
            start_token,
        )
        streams = start_results.get("streams") or []
        if not streams:
            raise CaptureBackendError("ScreenCast portal returned no video streams.")
        node_id = int(streams[0][0])

        restore_token = start_results.get("restore_token")
        if restore_token and self._restore_token_path is not None:
            _save_restore_token(self._restore_token_path, str(restore_token))

        # 4. OpenPipeWireRemote -> Unix FD
        result, fd_list = self._bus.call_with_unix_fd_list_sync(
            "org.freedesktop.portal.Desktop",
            "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.ScreenCast",
            "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (self._session_handle, {})),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            None,
            None,
        )
        if fd_list is None:
            raise CaptureBackendError("ScreenCast portal did not return a PipeWire FD list.")
        fd_index = int(result.unpack()[0])
        pw_fd = int(fd_list.get(fd_index))
        return node_id, pw_fd

    def _start_pipeline(self, node_id: int, fd: int) -> None:
        Gst = self._Gst

        pipeline = Gst.Pipeline.new("locallightcontrol-capture")
        src = Gst.ElementFactory.make("pipewiresrc", "src")
        convert = Gst.ElementFactory.make("videoconvert", "convert")
        scale = Gst.ElementFactory.make("videoscale", "scale")
        capsfilter = Gst.ElementFactory.make("capsfilter", "caps")
        sink = Gst.ElementFactory.make("appsink", "sink")
        if not all((pipeline, src, convert, scale, capsfilter, sink)):
            raise CaptureBackendError("Failed to construct GStreamer PipeWire pipeline elements.")

        src.set_property("fd", fd)
        src.set_property("path", str(node_id))
        src.set_property("do-timestamp", True)
        if src.find_property("keepalive-time") is not None:
            src.set_property("keepalive-time", 1000)
        if src.find_property("resend-last") is not None:
            src.set_property("resend-last", True)

        if scale.find_property("add-borders") is not None:
            scale.set_property("add-borders", False)
        if scale.find_property("method") is not None:
            try:
                scale.set_property("method", 3)  # lanczos pre-filter before area averaging
            except Exception:
                pass

        # Scale to an intermediate size (96x54 for a 3x3 grid) instead of directly to
        # 3x3 so GStreamer's videoscale does not alias huge regions into a few pixels.
        # Every pixel inside each cell is then area-averaged in Python.
        capture_w = self.width * 32
        capture_h = self.height * 18
        caps = Gst.Caps.from_string(
            f"video/x-raw,format=RGBA,width={capture_w},height={capture_h}"
        )
        capsfilter.set_property("caps", caps)

        sink.set_property("emit-signals", False)
        sink.set_property("max-buffers", 1)
        sink.set_property("drop", True)
        sink.set_property("sync", False)

        for element in (src, convert, scale, capsfilter, sink):
            pipeline.add(element)
        if not (src.link(convert) and convert.link(scale) and scale.link(capsfilter) and capsfilter.link(sink)):
            raise CaptureBackendError("Failed to link GStreamer PipeWire pipeline elements.")

        ret = pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            raise CaptureBackendError("Failed to start GStreamer PipeWire capture pipeline.")

        self._pipeline = pipeline
        self._appsink = sink

    def grab(self) -> PixelGrid:
        Gst = self._Gst
        timeout_ns = 0 if self._got_first_frame else self._first_frame_timeout_ns
        sample = self._appsink.emit("try-pull-sample", timeout_ns)
        if sample is None:
            # Static Wayland screen or between updates: reuse the latest frame without stalling.
            return self._last_grid

        buf = sample.get_buffer()
        caps = sample.get_caps()
        if buf is None or caps is None:
            return self._last_grid

        struct = caps.get_structure(0)
        frame_w = int(struct.get_value("width"))
        frame_h = int(struct.get_value("height"))

        ok, map_info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return self._last_grid
        try:
            grid = area_average_to_grid(
                map_info.data,
                src_width=frame_w,
                src_height=frame_h,
                grid_width=self.width,
                grid_height=self.height,
                bytes_per_pixel=4,
                bgr=False,
            )
            self._last_grid = grid
            self._got_first_frame = True
            return grid
        finally:
            buf.unmap(map_info)

    def close(self) -> None:
        if self._pipeline is not None:
            try:
                self._pipeline.set_state(self._Gst.State.NULL)
            except Exception:
                pass
            self._pipeline = None
            self._appsink = None

        if self._session_handle is not None:
            try:
                self._bus.call_sync(
                    "org.freedesktop.portal.Desktop",
                    self._session_handle,
                    "org.freedesktop.portal.Session",
                    "Close",
                    None,
                    None,
                    self._Gio.DBusCallFlags.NONE,
                    -1,
                    None,
                )
            except Exception:
                pass
            self._session_handle = None

        if self._pw_fd is not None:
            try:
                os.close(self._pw_fd)
            except OSError:
                pass
            self._pw_fd = None

    def __enter__(self) -> "PipeWirePortalCapturer":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


DEFAULT_FACTORIES: dict[str, Callable[[int, int], ScreenCapturer]] = {
    "pipewire": lambda w, h: PipeWirePortalCapturer(width=w, height=h),
    "mss": lambda w, h: MssCapturer(width=w, height=h),
    "pillow": lambda w, h: PillowCapturer(width=w, height=h),
}


def create_capturer(
    width: int = 3,
    height: int = 3,
    preferred: str = "auto",
    factories: dict[str, Callable[[int, int], ScreenCapturer]] | None = None,
    platform: str | None = None,
    env: dict[str, str] | None = None,
    log: Callable[[str], None] = print,
) -> ScreenCapturer:
    """Create the fastest available screen capturer for the current environment."""
    candidates = select_backend_order(preferred=preferred, platform=platform, env=env)
    registry = factories if factories is not None else DEFAULT_FACTORIES
    errors: list[str] = []

    for backend in candidates:
        factory = registry[backend]
        try:
            capturer = factory(width, height)
            return capturer
        except CaptureBackendError as exc:
            errors.append(f"{backend}: {exc}")
            if preferred == "auto":
                log(f"Note: {backend} capture unavailable ({exc}); trying next backend.")

    raise CaptureBackendError(
        "No screen capture backend could be initialized:\n  - " + "\n  - ".join(errors)
    )
