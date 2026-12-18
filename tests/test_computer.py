"""Screen geometry, screenshots, mouse and keyboard control, driven through a fake SDK worker."""

import asyncio
import atexit
import dataclasses
import hashlib
import itertools
import json
import math
import os
import shutil
import struct
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from typing import Any
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-computer-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp.computer import (  # noqa: E402
    BUTTON_BITS,
    CAPTURES_PER_MINUTE,
    CAPTURE_WINDOW_S,
    CHUNK_EVENTS,
    CLICK_GAP_MS,
    KEY_DELAY_MS,
    NOT_RUNNING_ERRORS,
    CaptureRateError,
    ComputerError,
    ComputerService,
    DisplayUnavailableError,
    Geometry,
    Shot,
    _explain,
    _interpolate,
    _png_size,
    _wrap,
    bmp_black_fraction,
)
from parallels_mcp.keys import KEY_CODES  # noqa: E402
from parallels_mcp.native import NativeError, NativeUnavailableError  # noqa: E402
from parallels_mcp.prl import CommandResult, PrlCommandError  # noqa: E402

UUID = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"
CTRL, SHIFT, ALT, SUPER = KEY_CODES["ctrl"], KEY_CODES["shift"], KEY_CODES["alt"], KEY_CODES["super"]


class FakeNative:
    """Stands in for NativeClient: records every call and answers with canned ``(result, blob)`` pairs."""

    def __init__(self, width: int = 1920, height: int = 1080, blob: bytes = b"\x89PNG-fake-frame") -> None:
        self.width, self.height, self.blob = width, height, blob
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.handlers: dict[str, Any] = {}

    async def call(self, op: str, *, timeout: float | None = None, **kwargs: Any) -> tuple[Any, bytes]:
        self.calls.append((op, {**kwargs, "timeout": timeout}))
        handler = self.handlers.get(op)
        if handler is not None:
            outcome = handler(kwargs) if callable(handler) else handler
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        if op == "display_info":
            return {"width": self.width, "height": self.height}, b""
        if op == "capture":
            return None, self.blob
        return None, b""

    def requests(self, op: str) -> list[dict[str, Any]]:
        return [kwargs for name, kwargs in self.calls if name == op]

    @property
    def ops(self) -> list[str]:
        return [name for name, _ in self.calls]


class FakePrlctl:
    """prlctl runner that never touches Parallels.

    Optionally writes a PNG where ``capture --file`` points; records every call with its stdin and timeout.
    """

    def __init__(self, png: bytes | None = None, returncode: int = 0, stderr: str = "") -> None:
        self.png, self.returncode, self.stderr = png, returncode, stderr
        self.calls: list[tuple[str, ...]] = []
        self.stdins: list[Any] = []
        self.timeouts: list[float] = []

    async def __call__(self, *args: str, timeout: float, stdin: Any = None) -> CommandResult:
        self.calls.append(args)
        self.stdins.append(stdin)
        self.timeouts.append(timeout)
        if "--file" in args and self.png is not None and self.returncode == 0:
            Path(args[args.index("--file") + 1]).write_bytes(self.png)
        return CommandResult(args=("prlctl", *args), returncode=self.returncode, stdout="", stderr=self.stderr)


async def forbidden_prlctl(*args: str, timeout: float, stdin: Any = None) -> CommandResult:
    raise AssertionError(f"prlctl must not be called here: {args}")


def link_down() -> NativeError:
    """The SDK is loaded but cannot reach this VM's display (not 'the VM is off'): the fallbacks should kick in."""

    return NativeError("Could not connect to the VM display", kind="sdk", name="PRL_ERR_DISP_CONNECTION_FAILED")


def sdk_missing() -> NativeUnavailableError:
    """What the real client raises for every operation once the worker reported that the SDK cannot be loaded."""

    return NativeUnavailableError("The Parallels Virtualization SDK is not installed", kind="unavailable")


def png_header(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IEND", b"")


class ServiceTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.native = FakeNative()
        self.prlctl = forbidden_prlctl
        self.service = self.make_service()

    def make_service(self, **kwargs: Any) -> ComputerService:
        return ComputerService(self.native, prlctl_runner=kwargs.pop("prlctl_runner", self.prlctl), **kwargs)

    # Helpers to read what reached the SDK worker.
    def mouse_events(self, call: int = -1) -> list[dict[str, Any]]:
        return self.native.requests("mouse")[call]["events"]

    def key_payload(self, call: int = -1) -> list[list[Any]]:
        return self.native.requests("keys")[call]["events"]


# ================================================================================================
# Geometry
# ================================================================================================


class GeometryFitTests(unittest.TestCase):
    def test_a_screen_within_the_limits_is_left_alone(self) -> None:
        g = Geometry.fit(1024, 768, 1280, 800)
        self.assertEqual((g.shot_width, g.shot_height), (1024, 768))
        self.assertEqual(g.scale, 1.0)
        self.assertEqual(g.describe(), {"screenshot_size": [1024, 768], "screen_size": [1024, 768], "scale": 1.0})

    def test_never_upscales(self) -> None:
        for width, height in ((640, 480), (200, 100), (1, 1), (1280, 800)):
            with self.subTest(size=(width, height)):
                g = Geometry.fit(width, height, 1280, 800)
                self.assertEqual((g.shot_width, g.shot_height), (width, height))
                self.assertEqual(g.scale, 1.0)

    def test_downscaling_keeps_the_aspect_ratio_and_fits_the_box(self) -> None:
        cases = {
            (2560, 1600): (1280, 800),
            (1920, 1080): (1280, 720),
            (3840, 2160): (1280, 720),
            (1080, 1920): (450, 800),
            (5120, 1440): (1280, 360),
            (2000, 2000): (800, 800),
        }
        for (width, height), expected in cases.items():
            with self.subTest(screen=(width, height)):
                g = Geometry.fit(width, height, 1280, 800)
                self.assertEqual((g.shot_width, g.shot_height), expected)

    def test_scale_is_the_ratio_of_shot_to_screen_width(self) -> None:
        g = Geometry.fit(2560, 1600, 1280, 800)
        self.assertEqual(g.scale, 0.5)
        self.assertEqual(g.describe()["scale"], 0.5)

    def test_result_never_exceeds_the_limits_and_keeps_the_ratio_for_many_sizes(self) -> None:
        for width in (800, 1366, 1440, 1512, 1728, 1920, 2560, 2880, 3024, 3456, 3840, 5120, 6016):
            for height in (600, 768, 900, 982, 1080, 1117, 1440, 1600, 1800, 2160, 3384):
                with self.subTest(screen=(width, height)):
                    g = Geometry.fit(width, height, 1280, 800)
                    self.assertLessEqual(g.shot_width, 1280)
                    self.assertLessEqual(g.shot_height, 800)
                    self.assertGreaterEqual(min(g.shot_width, g.shot_height), 1)
                    self.assertAlmostEqual(g.shot_width / g.shot_height, width / height, delta=1.5 / min(g.shot_width, g.shot_height) * (width / height + 1))

    def test_extreme_aspect_ratios_keep_at_least_one_pixel(self) -> None:
        g = Geometry.fit(100000, 10, 1280, 800)
        self.assertEqual((g.shot_width, g.shot_height), (1280, 1))
        g = Geometry.fit(10, 100000, 1280, 800)
        self.assertEqual((g.shot_width, g.shot_height), (1, 800))

    def test_an_empty_screen_is_reported_as_a_booting_vm(self) -> None:
        for width, height in ((0, 0), (0, 800), (1920, 0), (-1, 5)):
            with self.subTest(size=(width, height)):
                with self.assertRaisesRegex(ComputerError, "empty screen"):
                    Geometry.fit(width, height, 1280, 800)

    def test_geometry_is_immutable(self) -> None:
        g = Geometry.fit(1920, 1080, 1280, 800)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            g.shot_width = 1  # type: ignore[misc]

    def test_scale_of_a_degenerate_geometry_is_one(self) -> None:
        self.assertEqual(Geometry(0, 0, 10, 10).scale, 1.0)


class GeometryMappingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.half = Geometry.fit(2560, 1600, 1280, 800)  # screenshot is exactly half size
        self.identity = Geometry.fit(1024, 768, 1280, 800)
        self.odd = Geometry.fit(1512, 982, 1280, 800)  # non-integer scale

    def test_to_screen_scales_screenshot_pixels_up_to_guest_pixels(self) -> None:
        self.assertEqual(self.half.to_screen(0, 0), (0, 0))
        self.assertEqual(self.half.to_screen(100, 50), (200, 100))
        self.assertEqual(self.half.to_screen(639, 399), (1278, 798))
        self.assertEqual(self.identity.to_screen(10, 20), (10, 20))

    def test_to_screen_accepts_floats_and_rounds(self) -> None:
        self.assertEqual(self.half.to_screen(100.4, 50.4), (201, 101))
        self.assertEqual(self.half.to_screen("10", "20"), (20, 40))  # type: ignore[arg-type]

    def test_require_on_grid_names_the_screenshot_and_to_screen_still_clamps(self) -> None:
        from parallels_mcp.computer import ComputerError

        self.identity.require_on_grid(0, 0)
        self.identity.require_on_grid(self.identity.shot_width - 1, self.identity.shot_height - 1)
        with self.assertRaises(ComputerError):
            self.identity.require_on_grid(self.identity.shot_width, self.identity.shot_height)
        with self.assertRaises(ComputerError) as caught:
            self.identity.require_on_grid(self.identity.shot_width + 1, -1)
        message = str(caught.exception)
        self.assertIn(f"{self.identity.shot_width}×{self.identity.shot_height}", message)
        self.assertIn("last screenshot", message)
        self.assertEqual(self.identity.to_screen(99999, 99999), (self.identity.screen_width - 1, self.identity.screen_height - 1))

    def test_to_screen_clamps_to_the_screen(self) -> None:
        self.assertEqual(self.half.to_screen(-5, -1000), (0, 0))
        self.assertEqual(self.half.to_screen(1280, 800), (2559, 1599))
        self.assertEqual(self.half.to_screen(99999, 99999), (2559, 1599))
        self.assertEqual(self.identity.to_screen(1024, 768), (1023, 767))
        self.assertEqual(self.identity.to_screen(-1, 5000), (0, 767))

    def test_to_screen_always_lands_on_a_real_pixel(self) -> None:
        for geometry in (self.half, self.identity, self.odd):
            for x in range(-10, geometry.shot_width + 10, 37):
                for y in range(-10, geometry.shot_height + 10, 29):
                    with self.subTest(screen=(geometry.screen_width, geometry.screen_height), at=(x, y)):
                        sx, sy = geometry.to_screen(x, y)
                        self.assertTrue(0 <= sx < geometry.screen_width and 0 <= sy < geometry.screen_height)

    def test_edge_to_screen_maps_an_exclusive_far_edge_up_to_the_screen_size(self) -> None:
        self.assertEqual(self.half.edge_to_screen(1280, 800), (2560, 1600))
        self.assertEqual(self.half.edge_to_screen(100, 50), (200, 100))
        self.assertEqual(self.identity.edge_to_screen(1024, 768), (1024, 768))
        self.assertEqual(self.odd.edge_to_screen(self.odd.shot_width, self.odd.shot_height), (1512, 982))

    def test_edge_to_screen_clamps_to_the_size_not_to_the_last_pixel(self) -> None:
        self.assertEqual(self.half.edge_to_screen(99999, 99999), (2560, 1600))
        self.assertEqual(self.half.edge_to_screen(-5, -1000), (0, 0))
        self.assertEqual(self.identity.edge_to_screen(5000, -1), (1024, 0))

    def test_edge_to_screen_agrees_with_to_screen_away_from_the_far_edge(self) -> None:
        for x in range(0, 1270, 37):
            for y in range(0, 790, 29):
                with self.subTest(at=(x, y)):
                    self.assertEqual(self.half.edge_to_screen(x, y), self.half.to_screen(x, y))

    def test_edge_to_screen_accepts_floats_and_rounds(self) -> None:
        self.assertEqual(self.half.edge_to_screen(100.4, 50.4), (201, 101))

    def test_the_full_screenshot_always_maps_to_the_full_screen(self) -> None:
        for screen in ((2560, 1600), (1920, 1080), (1512, 982), (3840, 2160), (1080, 1920), (1024, 768), (800, 600)):
            with self.subTest(screen=screen):
                geometry = Geometry.fit(*screen, 1280, 800)
                self.assertEqual(geometry.edge_to_screen(geometry.shot_width, geometry.shot_height), screen)

    def test_to_shot_scales_guest_pixels_down(self) -> None:
        self.assertEqual(self.half.to_shot(200, 100), (100, 50))
        self.assertEqual(self.half.to_shot(2559, 1599), (1280, 800))
        self.assertEqual(self.identity.to_shot(10, 20), (10, 20))

    def test_round_trip_from_a_screenshot_pixel_stays_within_one_pixel(self) -> None:
        for geometry in (self.half, self.identity, self.odd, Geometry.fit(3840, 2160, 1280, 800), Geometry.fit(1080, 1920, 1280, 800)):
            for x in range(0, geometry.shot_width, 41):
                for y in range(0, geometry.shot_height, 37):
                    with self.subTest(screen=(geometry.screen_width, geometry.screen_height), at=(x, y)):
                        rx, ry = geometry.to_shot(*geometry.to_screen(x, y))
                        self.assertLessEqual(abs(rx - x), 1)
                        self.assertLessEqual(abs(ry - y), 1)

    def test_round_trip_from_a_guest_pixel_stays_within_the_scale_step(self) -> None:
        for geometry in (self.half, self.odd):
            step = math.ceil(1 / geometry.scale)
            for x in range(0, geometry.screen_width, 97):
                for y in range(0, geometry.screen_height, 89):
                    with self.subTest(screen=(geometry.screen_width, geometry.screen_height), at=(x, y)):
                        sx, sy = geometry.to_screen(*geometry.to_shot(x, y))
                        self.assertLessEqual(abs(sx - x), step)
                        self.assertLessEqual(abs(sy - y), step)

    def test_identity_geometry_round_trips_exactly(self) -> None:
        for x, y in ((0, 0), (5, 9), (1023, 767)):
            self.assertEqual(self.identity.to_screen(*self.identity.to_shot(x, y)), (x, y))


# ================================================================================================
# Interpolation (drag paths)
# ================================================================================================


class InterpolateTests(unittest.TestCase):
    def test_first_and_last_points_are_exactly_the_path_ends(self) -> None:
        for path in ([(0, 0), (100, 0)], [(10, 10), (310, 210)], [(500, 400), (20, 30)], [(0, 0), (1, 1)]):
            with self.subTest(path=path):
                points = _interpolate(path, steps_per_segment=10)
                self.assertEqual(points[0], tuple(path[0]))
                self.assertEqual(points[-1], tuple(path[-1]))

    def test_distance_from_the_start_never_decreases_along_a_straight_drag(self) -> None:
        for end in ((100, 0), (0, 250), (300, 200), (-120, 40), (7, 5)):
            with self.subTest(end=end):
                points = _interpolate([(50, 60), (50 + end[0], 60 + end[1])], steps_per_segment=20)
                distances = [math.hypot(x - 50, y - 60) for x, y in points]
                self.assertEqual(distances, sorted(distances))

    def test_motion_eases_in_and_out(self) -> None:
        points = _interpolate([(0, 0), (100, 0)], steps_per_segment=10)
        xs = [x for x, _ in points]
        steps = [b - a for a, b in zip(xs, xs[1:])]
        self.assertLess(steps[0], steps[len(steps) // 2])
        self.assertLess(steps[-1], steps[len(steps) // 2])

    def test_points_stay_on_the_line_between_the_ends(self) -> None:
        points = _interpolate([(0, 0), (100, 100)], steps_per_segment=8)
        self.assertTrue(all(x == y for x, y in points))

    def test_the_step_count_is_capped_by_steps_per_segment(self) -> None:
        self.assertEqual(len(_interpolate([(0, 0), (1000, 0)], steps_per_segment=4)), 1 + 4)
        self.assertEqual(len(_interpolate([(0, 0), (1000, 0)], steps_per_segment=40)), 1 + 40)

    def test_short_hops_are_not_oversampled(self) -> None:
        self.assertEqual(_interpolate([(0, 0), (5, 0)], steps_per_segment=20), [(0, 0), (5, 0)])
        self.assertEqual(len(_interpolate([(0, 0), (60, 0)], steps_per_segment=40)), 1 + 10, "about one sample per 6 px")

    def test_a_zero_length_segment_still_ends_where_it_started(self) -> None:
        self.assertEqual(_interpolate([(30, 40), (30, 40)], steps_per_segment=10), [(30, 40), (30, 40)])

    def test_a_multi_segment_path_passes_exactly_through_each_waypoint(self) -> None:
        path = [(0, 0), (200, 0), (200, 150), (50, 150)]
        points = _interpolate(path, steps_per_segment=12)
        for waypoint in path:
            self.assertIn(waypoint, points)
        self.assertEqual(points[-1], (50, 150))
        # the waypoints appear in path order
        positions = [points.index(w) for w in path]
        self.assertEqual(positions, sorted(positions))

    def test_a_single_point_path_is_just_that_point(self) -> None:
        self.assertEqual(_interpolate([(7, 8)], steps_per_segment=5), [(7, 8)])

    def test_coordinates_are_ints_even_for_float_input(self) -> None:
        points = _interpolate([(0.4, 0.6), (100.2, 50.7)], steps_per_segment=6)
        self.assertTrue(all(isinstance(x, int) and isinstance(y, int) for x, y in points))
        self.assertEqual(points[0], (0, 0))
        self.assertEqual(points[-1], (100, 51))


# ================================================================================================
# display_info / geometry / helpers
# ================================================================================================


class DisplayInfoTests(ServiceTestCase):
    async def test_display_info_is_cached_for_a_moment(self) -> None:
        first = await self.service.display_info(UUID)
        second = await self.service.display_info(UUID)
        self.assertEqual(first, {"width": 1920, "height": 1080})
        self.assertIs(first, second)
        self.assertEqual(len(self.native.requests("display_info")), 1)

    async def test_fresh_bypasses_and_refreshes_the_cache(self) -> None:
        await self.service.display_info(UUID)
        self.native.handlers["display_info"] = ({"width": 800, "height": 600}, b"")
        fresh = await self.service.display_info(UUID, fresh=True)
        self.assertEqual(fresh["width"], 800)
        self.assertEqual((await self.service.display_info(UUID))["width"], 800, "the fresh value replaces the cached one")
        self.assertEqual(len(self.native.requests("display_info")), 2)

    async def test_an_old_cache_entry_is_refetched(self) -> None:
        await self.service.display_info(UUID)
        stamp, info = self.service._screen_cache[UUID]
        self.service._screen_cache[UUID] = (stamp - 5.0, info)
        await self.service.display_info(UUID)
        self.assertEqual(len(self.native.requests("display_info")), 2)

    async def test_each_vm_is_cached_separately(self) -> None:
        await self.service.display_info(UUID)
        await self.service.display_info(OTHER)
        self.assertEqual([kw["uuid"] for kw in self.native.requests("display_info")], [UUID, OTHER])

    async def test_display_info_asks_the_worker_with_a_timeout(self) -> None:
        await self.service.display_info(UUID)
        self.assertEqual(self.native.requests("display_info")[0], {"uuid": UUID, "timeout": 20})

    async def test_worker_failures_become_readable_computer_errors(self) -> None:
        self.native.handlers["display_info"] = NativeError("raw", name="PRL_ERR_DISP_VM_IS_NOT_RUNNING")
        with self.assertRaises(ComputerError) as caught:
            await self.service.display_info(UUID)
        self.assertIn("not running", str(caught.exception))
        self.assertIsInstance(caught.exception.__cause__, NativeError)

    async def test_an_unavailable_sdk_is_not_wrapped(self) -> None:
        self.native.handlers["display_info"] = NativeUnavailableError("no SDK", kind="unavailable")
        with self.assertRaises(NativeUnavailableError):
            await self.service.display_info(UUID)

    async def test_geometry_uses_the_service_limit_or_an_override(self) -> None:
        self.native.width, self.native.height = 2560, 1600
        default = await self.service.geometry(UUID)
        self.assertEqual((default.shot_width, default.shot_height), (1280, 800))
        override = await self.service.geometry(UUID, (640, 400))
        self.assertEqual((override.shot_width, override.shot_height), (640, 400))
        self.assertEqual((override.screen_width, override.screen_height), (2560, 1600))

    async def test_the_agent_grid_follows_the_last_screenshot_it_was_shown(self) -> None:
        self.native.width, self.native.height = 2560, 1600
        self.service.remember_grid(UUID, Geometry.fit(2560, 1600, 800, 800))
        grid = await self.service.geometry(UUID, (1280, 800), agent_grid=True)
        self.assertEqual((grid.shot_width, grid.shot_height), (800, 500))
        self.assertEqual(grid.to_screen(400, 250), (1280, 800))
        # Callers that do not ask for the agent's grid keep the configured size.
        plain = await self.service.geometry(UUID, (1280, 800))
        self.assertEqual((plain.shot_width, plain.shot_height), (1280, 800))

    async def test_forget_drops_the_pointer_held_buttons_and_grid_of_one_vm(self) -> None:
        await self.service.button(UUID, down=True, x=5, y=6)
        await self.service.move(OTHER, 1, 2)
        self.service.remember_grid(UUID, Geometry.fit(1920, 1080, 640, 400))
        self.service.forget(UUID)
        self.assertIsNone(self.service.cursor(UUID))
        self.assertNotIn(UUID, self.service._held)
        self.assertNotIn(UUID, self.service._grid)
        self.assertEqual(self.service.cursor(OTHER), (1, 2), "other VMs are untouched")
        with self.assertRaisesRegex(ComputerError, "pass x and y"):
            await self.service.button(UUID, down=False)  # the old position is not trusted after a restart

    async def test_a_resolution_change_drops_the_remembered_grid(self) -> None:
        self.service.remember_grid(UUID, Geometry.fit(2560, 1600, 800, 800))
        self.native.width, self.native.height = 1920, 1080
        grid = await self.service.geometry(UUID, (1280, 800), agent_grid=True)
        self.assertEqual((grid.screen_width, grid.shot_width, grid.shot_height), (1920, 1280, 720))

    async def test_set_max_size_changes_the_default_and_has_a_floor(self) -> None:
        self.native.width, self.native.height = 2560, 1600
        self.service.set_max_size(1000, 625)
        geometry = await self.service.geometry(UUID)
        self.assertEqual((geometry.shot_width, geometry.shot_height), (1000, 625))
        self.service.set_max_size(10, 20)
        self.assertEqual(self.service._max_size, (200, 200))

    async def test_the_constructor_limit_is_honoured(self) -> None:
        service = self.make_service(max_size=(640, 400))
        self.native.width, self.native.height = 1280, 800
        self.assertEqual((await service.geometry(UUID)).shot_width, 640)

    async def test_the_native_client_is_exposed(self) -> None:
        self.assertIs(self.service.native, self.native)


class ExplainTests(unittest.TestCase):
    def test_known_sdk_errors_get_plain_explanations(self) -> None:
        for name in ("PRL_ERR_IO_STOPPED", "PRL_ERR_DISP_VM_IS_NOT_STARTED", "PRL_ERR_DISP_VM_IS_NOT_RUNNING"):
            with self.subTest(name=name):
                self.assertIn("not running", _explain(NativeError("raw", name=name)))
        self.assertIn("Lost the display connection", _explain(NativeError("raw", name="PRL_ERR_IO_NO_CONNECTION")))
        self.assertIn("vm_list", _explain(NativeError("raw", name="PRL_ERR_IO_UNKNOWN_VM_ID")))

    def test_unknown_errors_keep_the_original_message(self) -> None:
        self.assertEqual(_explain(NativeError("something odd")), "something odd")
        self.assertEqual(_explain(NativeError("something odd", name="PRL_ERR_NEW_THING")), "something odd")


class PngSizeTests(unittest.TestCase):
    def test_reads_the_ihdr_dimensions(self) -> None:
        self.assertEqual(_png_size(png_header(2560, 1600)), (2560, 1600))
        self.assertEqual(_png_size(png_header(1, 1)), (1, 1))

    def test_rejects_anything_that_is_not_a_png(self) -> None:
        for data in (b"", b"GIF89a....", b"\xff\xd8\xff\xe0" + b"0" * 40, b"%PDF-1.7"):
            with self.subTest(data=data[:8]):
                with self.assertRaisesRegex(ComputerError, "not a PNG"):
                    _png_size(data)


class CaptureRateTests(ServiceTestCase):
    def test_the_cap_is_above_a_one_hertz_wait_and_is_not_a_setting(self) -> None:
        self.assertGreater(CAPTURES_PER_MINUTE, 60)
        self.assertEqual(CAPTURE_WINDOW_S, 60.0)
        self.assertEqual(ComputerService.note_capture.__code__.co_varnames[:2], ("self", "uuid"))

    def test_ninety_captures_in_one_minute_are_allowed_and_the_next_is_not(self) -> None:
        now = 1_000.0
        for _ in range(CAPTURES_PER_MINUTE):
            self.service.note_capture(UUID, now=now)
        with self.assertRaises(CaptureRateError) as caught:
            self.service.note_capture(UUID, now=now)
        message = str(caught.exception)
        self.assertIn("Slow down", message)
        self.assertIn("vm_run", message)
        self.assertIn("vm_act", message)
        self.assertIn(str(CAPTURES_PER_MINUTE), message)
        self.assertIsInstance(caught.exception, ComputerError)

    def test_a_capture_from_the_previous_minute_no_longer_counts(self) -> None:
        now = 1_000.0
        for _ in range(CAPTURES_PER_MINUTE):
            self.service.note_capture(UUID, now=now)
        with self.assertRaises(CaptureRateError):
            self.service.note_capture(UUID, now=now + CAPTURE_WINDOW_S - 0.001)
        self.service.note_capture(UUID, now=now + CAPTURE_WINDOW_S)

    def test_a_rejected_capture_does_not_take_a_slot(self) -> None:
        now = 1_000.0
        for _ in range(CAPTURES_PER_MINUTE):
            self.service.note_capture(UUID, now=now)
        with self.assertRaises(CaptureRateError):
            self.service.note_capture(UUID, now=now)
        self.assertEqual(len(self.service._captures[UUID]), CAPTURES_PER_MINUTE)

    def test_each_vm_has_its_own_budget(self) -> None:
        now = 1_000.0
        for _ in range(CAPTURES_PER_MINUTE):
            self.service.note_capture(UUID, now=now)
        self.service.note_capture(OTHER, now=now)
        with self.assertRaises(CaptureRateError):
            self.service.note_capture(UUID, now=now)


# ================================================================================================
# Screenshots
# ================================================================================================


class ScreenshotTests(ServiceTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.native.width, self.native.height = 2560, 1600

    async def test_the_capture_is_scaled_down_to_the_screenshot_grid(self) -> None:
        shot = await self.service.screenshot(UUID)
        request = self.native.requests("capture")[0]
        self.assertEqual(request["scale_to"], [1280, 800])
        self.assertEqual(request["region"], [0, 0, 2560, 1600])
        self.assertEqual(request["format"], "png")
        self.assertEqual(request["quality"], -1)
        self.assertEqual(request["uuid"], UUID)
        self.assertEqual(request["timeout"], 30)
        self.assertEqual(shot.data, self.native.blob)
        self.assertEqual(shot.mime_type, "image/png")
        self.assertEqual(shot.image_size, (1280, 800))
        self.assertIsNone(shot.region)
        self.assertEqual((shot.geometry.screen_width, shot.geometry.screen_height), (2560, 1600))
        self.assertEqual((shot.geometry.shot_width, shot.geometry.shot_height), (1280, 800))
        self.assertAlmostEqual(shot.captured_at, time.time(), delta=5)

    async def test_a_zoom_region_is_read_in_the_grid_the_agent_saw(self) -> None:
        self.native.width, self.native.height = 2560, 1600
        agent_grid = Geometry.fit(2560, 1600, 640, 400)  # the agent's last screenshot was 640x400
        shot = await self.service.screenshot(UUID, region=[0, 0, 320, 200], region_grid=agent_grid)
        self.assertEqual(self.native.requests("capture")[-1]["region"], [0, 0, 1280, 800], "half of the screen, not a quarter")
        self.assertEqual(shot.region, (0, 0, 1280, 800))

    async def test_a_zoom_grid_for_another_screen_size_is_ignored(self) -> None:
        self.native.width, self.native.height = 2560, 1600
        stale = Geometry.fit(1920, 1080, 640, 400)  # taken before a resolution change
        await self.service.screenshot(UUID, region=[0, 0, 640, 400], region_grid=stale)
        self.assertEqual(self.native.requests("capture")[-1]["region"], [0, 0, 1280, 800], "falls back to this call's grid")

    async def test_a_steady_screenshot_waits_for_two_captures_that_agree(self) -> None:
        # The first capture after a window opens can show the screen without it.
        frames = iter([b"stale-desktop", b"half-drawn", b"dialog", b"dialog", b"never-read"])
        self.native.handlers["capture"] = lambda kwargs: (None, next(frames))
        shot = await self.service.steady_screenshot(UUID)
        self.assertEqual(shot.data, b"dialog")
        self.assertEqual(len(self.native.requests("capture")), 4)

    async def test_a_still_screen_costs_one_extra_capture(self) -> None:
        shot = await self.service.steady_screenshot(UUID, max_size=(640, 400))
        self.assertEqual(shot.data, self.native.blob)
        captures = self.native.requests("capture")
        self.assertEqual(len(captures), 2)
        self.assertEqual({tuple(c["scale_to"]) for c in captures}, {(640, 400)}, "the options apply to every capture")

    async def test_raw_and_steady_frames_are_not_counted_toward_the_cap(self) -> None:
        for _ in range(CAPTURES_PER_MINUTE + 5):
            await self.service.screenshot(UUID)
        await self.service.steady_screenshot(UUID)
        self.assertEqual(self.service._captures, {})

    async def test_a_screen_that_keeps_changing_returns_the_latest_frame(self) -> None:
        counter = iter(range(100))
        self.native.handlers["capture"] = lambda kwargs: (None, f"frame-{next(counter)}".encode())
        shot = await self.service.steady_screenshot(UUID, attempts=4)
        self.assertEqual(shot.data, b"frame-3")
        self.assertEqual(len(self.native.requests("capture")), 4)

    async def test_scale_to_follows_the_guest_size_and_the_limit(self) -> None:
        cases = [((1920, 1080), None, [1280, 720]), ((1920, 1080), (960, 600), [960, 540]), ((1024, 768), None, [1024, 768]),
                 ((3840, 2160), None, [1280, 720]), ((1080, 1920), None, [450, 800])]
        for guest, limit, expected in cases:
            with self.subTest(guest=guest, limit=limit):
                native = FakeNative(*guest)
                service = ComputerService(native, prlctl_runner=forbidden_prlctl)
                await service.screenshot(UUID, max_size=limit)
                self.assertEqual(native.requests("capture")[0]["scale_to"], expected)
                self.assertEqual(native.requests("capture")[0]["region"], [0, 0, *guest])

    async def test_the_guest_size_is_looked_up_afresh_for_every_screenshot(self) -> None:
        await self.service.screenshot(UUID)
        self.native.handlers["display_info"] = ({"width": 1280, "height": 720}, b"")
        shot = await self.service.screenshot(UUID)
        self.assertEqual(len(self.native.requests("display_info")), 2, "the guest may have changed resolution")
        self.assertEqual(self.native.requests("capture")[1]["scale_to"], [1280, 720])
        self.assertEqual(shot.geometry.scale, 1.0)

    async def test_jpeg_and_png_formats(self) -> None:
        for given, fmt, mime in (("jpeg", "jpeg", "image/jpeg"), ("JPG", "jpeg", "image/jpeg"), ("Jpeg", "jpeg", "image/jpeg"),
                                 ("png", "png", "image/png"), ("PNG", "png", "image/png"), ("gif", "png", "image/png")):
            with self.subTest(format=given):
                shot = await self.service.screenshot(UUID, image_format=given)
                self.assertEqual(self.native.requests("capture")[-1]["format"], fmt)
                self.assertEqual(shot.mime_type, mime)

    async def test_quality_is_passed_through(self) -> None:
        await self.service.screenshot(UUID, image_format="jpeg", quality=70)
        self.assertEqual(self.native.requests("capture")[-1]["quality"], 70)
        await self.service.screenshot(UUID, image_format="jpeg", quality=None)  # type: ignore[arg-type]
        self.assertEqual(self.native.requests("capture")[-1]["quality"], -1)

    async def test_a_zoomed_region_is_given_in_screenshot_coordinates(self) -> None:
        shot = await self.service.screenshot(UUID, region=[100, 50, 200, 100])
        request = self.native.requests("capture")[0]
        self.assertEqual(request["region"], [200, 100, 400, 200], "guest pixels")
        self.assertEqual(request["scale_to"], [400, 200], "small regions are not upscaled")
        self.assertEqual(shot.region, (200, 100, 400, 200))
        self.assertEqual(shot.image_size, (400, 200))

    async def test_a_large_region_is_scaled_down_to_the_limit(self) -> None:
        await self.service.screenshot(UUID, region=[0, 0, 800, 500])
        request = self.native.requests("capture")[0]
        self.assertEqual(request["region"], [0, 0, 1600, 1000])
        self.assertEqual(request["scale_to"], [1280, 800])
        # With a different limit the screenshot grid is different (640x400 here), and so are region coordinates.
        await self.service.screenshot(UUID, region=[0, 0, 400, 250], max_size=(640, 400))
        second = self.native.requests("capture")[1]
        self.assertEqual(second["region"], [0, 0, 1600, 1000])
        self.assertEqual(second["scale_to"], [640, 400])

    async def test_a_region_is_clamped_to_the_screen(self) -> None:
        shot = await self.service.screenshot(UUID, region=[1200, 700, 500, 500])
        x, y, w, h = shot.region
        self.assertEqual((x, y), (2400, 1400))
        self.assertLessEqual(x + w, 2560)
        self.assertLessEqual(y + h, 1600)

    async def test_a_region_covering_the_whole_screenshot_captures_the_whole_screen(self) -> None:
        # The region's far edge is exclusive, so it may reach the screen size (it used to stop one pixel short).
        shot = await self.service.screenshot(UUID, region=[0, 0, 1280, 800])
        self.assertEqual(shot.region, (0, 0, 2560, 1600))
        self.assertEqual(shot.image_size, (1280, 800))
        self.assertEqual(self.native.requests("capture")[0]["region"], [0, 0, 2560, 1600])

    async def test_a_region_touching_the_bottom_right_corner_includes_the_last_pixels(self) -> None:
        shot = await self.service.screenshot(UUID, region=[1200, 700, 80, 100])
        self.assertEqual(shot.region, (2400, 1400, 160, 200))

    async def test_a_region_reaching_past_the_corner_stops_at_the_screen_edge(self) -> None:
        shot = await self.service.screenshot(UUID, region=[1200, 700, 500, 500])
        self.assertEqual(shot.region, (2400, 1400, 160, 200))

    async def test_a_region_entirely_past_the_corner_is_a_single_pixel_wide_strip_not_an_error(self) -> None:
        shot = await self.service.screenshot(UUID, region=[2000, 100, 50, 50])
        x, y, w, h = shot.region
        self.assertEqual((x, w), (2559, 1))
        self.assertGreaterEqual(h, 1)

    async def test_a_region_starting_off_the_top_left_is_cut_at_the_edge(self) -> None:
        shot = await self.service.screenshot(UUID, region=[-50, -20, 150, 70])
        self.assertEqual(shot.region, (0, 0, 200, 100))

    async def test_a_region_in_the_middle_is_unaffected_by_the_edge_handling(self) -> None:
        shot = await self.service.screenshot(UUID, region=[10, 20, 30, 40])
        self.assertEqual(shot.region, (20, 40, 60, 80))

    async def test_bad_regions_are_rejected_before_capturing(self) -> None:
        for region in ([1, 2, 3], [1, 2, 3, 4, 5], [], [0, 0, 0, 10], [0, 0, 10, 0], [0, 0, -5, 10], [0, 0, 10, -5]):
            with self.subTest(region=region):
                with self.assertRaises(ComputerError):
                    await self.service.screenshot(UUID, region=region)
        self.assertEqual(self.native.requests("capture"), [])

    async def test_errors_that_are_not_a_broken_display_link_are_raised_with_an_explanation(self) -> None:
        cases = [
            (NativeError("raw", kind="crash", name="PRL_ERR_IO_NO_CONNECTION"), "Lost the display connection"),
            (NativeError("raw", kind="sdk", name="PRL_ERR_IO_STOPPED"), "not running"),
            (NativeError("raw", kind="internal", name="PRL_ERR_DISP_VM_IS_NOT_STARTED"), "not running"),
            (NativeError("raw", kind="sdk", name="PRL_ERR_DISP_VM_IS_NOT_RUNNING"), "not running"),
            (NativeError("worker timed out", kind="timeout"), "worker timed out"),
            (NativeError("TypeError: bad argument", kind="invalid"), "TypeError: bad argument"),
        ]
        for error, needle in cases:
            with self.subTest(kind=error.kind, name=error.name):
                self.native.handlers["capture"] = error
                with self.assertRaises(ComputerError) as caught:
                    await self.service.screenshot(UUID)  # prlctl is forbidden here: no fallback may be attempted
                self.assertIs(type(caught.exception), ComputerError, "a plain error, not a broken-link error")
                self.assertIn(needle, str(caught.exception))
                self.assertIs(caught.exception.__cause__, error)

    async def test_a_screenshot_is_a_frozen_value(self) -> None:
        shot = await self.service.screenshot(UUID)
        self.assertIsInstance(shot, Shot)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            shot.data = b""  # type: ignore[misc]


class FallbackScreenshotTests(ServiceTestCase):
    """When the SDK display link fails (VM on, link broken) screenshots go through ``prlctl capture`` (+ ``sips``)."""

    def setUp(self) -> None:
        super().setUp()
        self.native.handlers["display_info"] = lambda kwargs: link_down()
        self.native.handlers["capture"] = lambda kwargs: link_down()

    def prlctl_with(self, png: bytes | None = None, **kwargs: Any) -> ComputerService:
        self.prlctl = FakePrlctl(png, **kwargs)
        return self.make_service(prlctl_runner=self.prlctl)

    async def test_small_screens_are_returned_as_captured(self) -> None:
        png = png_header(800, 600)
        service = self.prlctl_with(png)
        with mock.patch("parallels_mcp.computer.run_argv", new=mock.AsyncMock()) as sips:
            shot = await service.screenshot(UUID)
        sips.assert_not_awaited()
        self.assertEqual(shot.data, png)
        self.assertEqual(shot.mime_type, "image/png")
        self.assertEqual(shot.image_size, (800, 600))
        self.assertEqual((shot.geometry.screen_width, shot.geometry.shot_width), (800, 800))
        self.assertIsNone(shot.region)
        self.assertEqual(len(self.prlctl.calls), 1, "one capture gives both the picture and its size")
        args = self.prlctl.calls[0]
        self.assertEqual((args[0], args[1], args[2]), ("capture", UUID, "--file"))
        self.assertEqual(self.prlctl.timeouts, [30.0])
        self.assertEqual(self.native.requests("capture"), [], "the SDK capture is not attempted once the link is known to be down")

    async def test_large_screens_are_scaled_with_sips(self) -> None:
        service = self.prlctl_with(png_header(2560, 1600))
        sips = mock.AsyncMock(return_value=CommandResult(args=("sips",), returncode=0, stdout="", stderr=""))
        with mock.patch("parallels_mcp.computer.run_argv", new=sips):
            shot = await service.screenshot(UUID)
        sips.assert_awaited_once()
        args = sips.await_args.args
        self.assertEqual(args[:5], ("sips", "-z", "800", "1280", args[4]))
        self.assertTrue(args[4].endswith("screen.png"))
        self.assertEqual(shot.image_size, (1280, 800))
        self.assertEqual((shot.geometry.screen_width, shot.geometry.screen_height), (2560, 1600))

    async def test_the_limit_override_applies(self) -> None:
        service = self.prlctl_with(png_header(1920, 1080))
        sips = mock.AsyncMock()
        with mock.patch("parallels_mcp.computer.run_argv", new=sips):
            shot = await service.screenshot(UUID, max_size=(960, 600))
        self.assertEqual(shot.image_size, (960, 540))
        self.assertEqual(sips.await_args.args[2:4], ("540", "960"))

    async def test_a_jpeg_request_is_converted_with_sips(self) -> None:
        service = self.prlctl_with(png_header(800, 600))

        async def sips(*args: str, timeout: float) -> CommandResult:
            Path(args[args.index("--out") + 1]).write_bytes(b"\xff\xd8converted")
            return CommandResult(args=args, returncode=0, stdout="", stderr="")

        with mock.patch("parallels_mcp.computer.run_argv", new=sips):
            shot = await service.screenshot(UUID, image_format="jpeg", quality=70)
        self.assertEqual((shot.mime_type, shot.data), ("image/jpeg", b"\xff\xd8converted"))

    async def test_when_conversion_fails_the_png_is_returned_and_labelled_as_such(self) -> None:
        png = png_header(800, 600)
        service = self.prlctl_with(png)
        failing = mock.AsyncMock(return_value=CommandResult(args=("sips",), returncode=1, stdout="", stderr="sips: error"))
        with mock.patch("parallels_mcp.computer.run_argv", new=failing):
            shot = await service.screenshot(UUID, image_format="jpeg", quality=70)
        self.assertEqual((shot.mime_type, shot.data), ("image/png", png), "the caller must be able to tell what it got")

    async def test_prlctl_failure_is_raised_with_its_output(self) -> None:
        service = self.prlctl_with(returncode=1, stderr="The VM is not running")
        with self.assertRaises(PrlCommandError) as caught:
            await service.screenshot(UUID)
        self.assertIn("not running", str(caught.exception))

    async def test_a_non_png_capture_is_rejected(self) -> None:
        service = self.prlctl_with(b"\xff\xd8\xff not a png")
        with self.assertRaisesRegex(ComputerError, "not a PNG"):
            await service.screenshot(UUID)

    async def test_the_scratch_file_is_removed(self) -> None:
        service = self.prlctl_with(png_header(800, 600))
        await service.screenshot(UUID)
        self.assertEqual(len(self.prlctl.calls), 1)
        self.assertFalse(Path(self.prlctl.calls[0][3]).exists())
        self.assertFalse(Path(self.prlctl.calls[0][3]).parent.exists())

    async def test_when_only_the_capture_fails_the_size_still_comes_from_the_sdk(self) -> None:
        del self.native.handlers["display_info"]
        png = png_header(800, 600)
        service = self.prlctl_with(png)
        shot = await service.screenshot(UUID)
        self.assertEqual(len(self.prlctl.calls), 1, "no extra capture just to learn the size")
        self.assertEqual(len(self.native.requests("capture")), 1, "the SDK was tried first")
        self.assertEqual(shot.data, png)

    async def test_a_zoom_cannot_fall_back_and_says_so_with_a_computer_error(self) -> None:
        del self.native.handlers["display_info"]
        with self.assertRaises(DisplayUnavailableError) as caught:
            await self.service.screenshot(UUID, region=[0, 0, 100, 100])  # prlctl is forbidden: no fallback
        self.assertIsInstance(caught.exception, ComputerError)
        self.assertIn("Could not connect to the VM display", str(caught.exception))

    async def test_a_zoom_with_the_link_down_from_the_start_says_that_zooming_needs_it(self) -> None:
        service = self.prlctl_with(png_header(800, 600))
        with self.assertRaisesRegex(ComputerError, "Zooming needs the Parallels SDK display link"):
            await service.screenshot(UUID, region=[0, 0, 100, 100])
        self.assertEqual(self.prlctl.calls, [], "there is no CLI zoom, so prlctl is not even tried")

    async def test_a_zoom_without_the_sdk_says_that_zooming_needs_it(self) -> None:
        # Fixed: this used to surface the raw SDK error, because the size lookup swallowed the failure first.
        self.native.handlers["display_info"] = lambda kwargs: sdk_missing()
        service = self.prlctl_with(png_header(800, 600))
        with self.assertRaisesRegex(ComputerError, "Zooming needs"):
            await service.screenshot(UUID, region=[0, 0, 100, 100])
        self.assertEqual(self.prlctl.calls, [])

    async def test_the_sdk_failing_only_at_capture_time_falls_back_for_a_full_screenshot(self) -> None:
        del self.native.handlers["display_info"]
        self.native.handlers["capture"] = lambda kwargs: sdk_missing()
        png = png_header(800, 600)
        service = self.prlctl_with(png)
        shot = await service.screenshot(UUID)
        self.assertEqual(shot.data, png)
        self.assertEqual(len(self.prlctl.calls), 1)

    async def test_the_sdk_failing_only_at_capture_time_cannot_zoom(self) -> None:
        del self.native.handlers["display_info"]
        self.native.handlers["capture"] = lambda kwargs: sdk_missing()
        with self.assertRaisesRegex(ComputerError, "Zooming needs"):
            await self.service.screenshot(UUID, region=[0, 0, 100, 100])  # prlctl is forbidden: nothing to fall back to


# ================================================================================================
# Settle / change detection
# ================================================================================================


class SettleTests(ServiceTestCase):
    def frames(self, *blobs: bytes) -> None:
        sequence = iter(blobs)
        last = blobs[-1]
        self.native.handlers["capture"] = lambda kw: (None, next(sequence, last))

    @property
    def captures(self) -> int:
        return len(self.native.requests("capture"))

    async def settle(self, **kwargs: Any) -> bool:
        options = {"timeout_s": 2.0, "interval_s": 0.001, "min_wait_s": 0.0, **kwargs}
        return await self.service.wait_until_settled(UUID, **options)

    async def test_a_still_screen_settles_after_three_identical_frames(self) -> None:
        self.assertTrue(await self.settle())
        self.assertEqual(self.captures, 3)

    async def test_stable_frames_is_configurable(self) -> None:
        self.assertTrue(await self.settle(stable_frames=5))
        self.assertEqual(self.captures, 5)

    async def test_a_screen_that_keeps_changing_never_settles(self) -> None:
        counter = itertools.count()
        self.native.handlers["capture"] = lambda kw: (None, str(next(counter)).encode())
        self.assertFalse(await self.settle(timeout_s=0.05))
        self.assertGreater(self.captures, 3)

    async def test_the_count_restarts_when_the_picture_changes(self) -> None:
        self.frames(b"A", b"B", b"C", b"C", b"C")
        self.assertTrue(await self.settle())
        self.assertEqual(self.captures, 5)

    async def test_two_equal_frames_in_a_row_are_not_enough_by_default(self) -> None:
        """A half-drawn dialog can repeat once; three identical frames are needed."""

        self.frames(b"A", b"A", b"B", b"B", b"B")
        self.assertTrue(await self.settle())
        self.assertEqual(self.captures, 5)

    async def test_it_waits_min_wait_before_the_first_capture(self) -> None:
        stamps: list[float] = []

        def capture(kwargs: dict[str, Any]) -> tuple[None, bytes]:
            stamps.append(time.monotonic())
            return None, b"same"

        self.native.handlers["capture"] = capture
        started = time.monotonic()
        self.assertTrue(await self.settle(min_wait_s=0.08, timeout_s=2.0))
        self.assertGreaterEqual(stamps[0] - started, 0.07)

    async def test_the_timeout_covers_the_minimum_wait(self) -> None:
        started = time.monotonic()
        settled = await self.settle(min_wait_s=0.2, timeout_s=0.05)
        self.assertFalse(settled, "no time left to confirm the screen is still")
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(self.captures, 1)

    async def test_a_capture_error_means_not_settled_rather_than_raising(self) -> None:
        self.native.handlers["capture"] = NativeError("worker died", kind="crash")
        self.assertFalse(await self.settle())

    async def test_an_error_after_the_first_frame_also_stops_the_wait(self) -> None:
        answers = iter([(None, b"A"), NativeError("worker died", kind="crash")])

        def handler(kw: dict[str, Any]) -> Any:
            return next(answers)

        self.native.handlers["capture"] = handler
        self.assertFalse(await self.settle())
        self.assertEqual(self.captures, 2)

    async def test_a_display_error_means_not_settled(self) -> None:
        self.native.handlers["display_info"] = NativeError("raw", name="PRL_ERR_IO_STOPPED")
        self.assertFalse(await self.settle())

    async def test_wait_for_change_returns_true_when_the_picture_changes(self) -> None:
        self.frames(b"A", b"A", b"A", b"B")
        self.assertTrue(await self.service.wait_for_change(UUID, timeout_s=2.0, interval_s=0.001))
        self.assertEqual(self.captures, 4)

    async def test_wait_for_change_times_out_on_a_still_screen(self) -> None:
        self.assertFalse(await self.service.wait_for_change(UUID, timeout_s=0.05, interval_s=0.001))
        self.assertGreater(self.captures, 1)


class FingerprintTests(ServiceTestCase):
    async def test_fingerprint_captures_a_tiny_frame(self) -> None:
        await self.service.fingerprint(UUID)
        request = self.native.requests("capture")[0]
        self.assertEqual(request["scale_to"], [192, 108])
        self.assertEqual(request["region"], [0, 0, 1920, 1080])
        self.assertEqual((request["format"], request["quality"], request["timeout"]), ("png", -1, 20))

    async def test_fingerprint_size_is_configurable(self) -> None:
        await self.service.fingerprint(UUID, (96, 60))
        self.assertEqual(self.native.requests("capture")[0]["scale_to"], [96, 54])

    async def test_equal_frames_hash_equal_and_different_frames_differ(self) -> None:
        a1 = await self.service.fingerprint(UUID)
        a2 = await self.service.fingerprint(UUID)
        self.native.blob = b"another picture"
        b = await self.service.fingerprint(UUID)
        self.assertEqual(a1, a2)
        self.assertNotEqual(a1, b)
        self.assertRegex(a1, r"^[0-9a-f]{24}$")
        self.assertEqual(a1, hashlib.blake2b(b"\x89PNG-fake-frame", digest_size=12).hexdigest())


# ================================================================================================
# Mouse
# ================================================================================================


class ClickTests(ServiceTestCase):
    async def test_left_click_moves_then_presses_then_releases(self) -> None:
        await self.service.click(UUID, 10, 20)
        self.assertEqual(self.native.ops, ["mouse"])
        self.assertEqual(
            self.mouse_events(),
            [
                {"x": 10, "y": 20, "buttons": 0, "delay_ms": 25},
                {"x": 10, "y": 20, "buttons": 1, "delay_ms": 30},
                {"x": 10, "y": 20, "buttons": 0, "delay_ms": 0},
            ],
        )
        request = self.native.requests("mouse")[0]
        self.assertEqual((request["uuid"], request["timeout"]), (UUID, 30))

    async def test_each_button_has_its_own_bit(self) -> None:
        self.assertEqual(BUTTON_BITS, {"left": 1, "right": 2, "middle": 4, "back": 8, "forward": 16})
        for name, bit in BUTTON_BITS.items():
            with self.subTest(button=name):
                await self.service.click(UUID, 5, 6, button=name)  # type: ignore[arg-type]
                press, release = self.mouse_events()[1], self.mouse_events()[2]
                self.assertEqual((press["buttons"], release["buttons"]), (bit, 0))

    async def test_an_unknown_button_is_rejected_before_anything_is_sent(self) -> None:
        with self.assertRaisesRegex(ComputerError, "unknown mouse button 'side'.*left, right, middle, back or forward"):
            await self.service.click(UUID, 1, 1, button="side")  # type: ignore[arg-type]
        self.assertEqual(self.native.calls, [])

    async def test_double_and_triple_clicks_repeat_press_and_release(self) -> None:
        for count in (2, 3):
            with self.subTest(count=count):
                await self.service.click(UUID, 3, 4, count=count)
                events = self.mouse_events()
                self.assertEqual([e["buttons"] for e in events], [0] + [1, 0] * count)
                releases = [e for e in events if e["buttons"] == 0][1:]
                self.assertEqual([e["delay_ms"] for e in releases], [CLICK_GAP_MS] * (count - 1) + [0])
                self.assertTrue(all((e["x"], e["y"]) == (3, 4) for e in events))

    async def test_click_count_must_be_one_to_three(self) -> None:
        for count in (0, 4, -1, 10):
            with self.subTest(count=count):
                with self.assertRaisesRegex(ComputerError, "1, 2 or 3"):
                    await self.service.click(UUID, 1, 1, count=count)
        self.assertEqual(self.native.calls, [])

    async def test_hold_ms_lengthens_the_press_but_never_shortens_it(self) -> None:
        await self.service.click(UUID, 1, 1, hold_ms=500)
        self.assertEqual(self.mouse_events()[1]["delay_ms"], 500)
        await self.service.click(UUID, 1, 1, hold_ms=5)
        self.assertEqual(self.mouse_events()[1]["delay_ms"], 30)

    async def test_modifiers_are_held_around_the_click(self) -> None:
        await self.service.click(UUID, 8, 9, modifiers=["ctrl", "shift"])
        self.assertEqual(self.native.ops, ["keys", "mouse", "keys"])
        self.assertEqual(self.key_payload(0), [[CTRL, True, 15], [SHIFT, True, 15]])
        self.assertEqual(self.key_payload(1), [[SHIFT, False, 15], [CTRL, False, 15]], "released in reverse order")

    async def test_modifier_aliases_are_accepted(self) -> None:
        await self.service.click(UUID, 8, 9, modifiers=["Cmd", "Option"])
        self.assertEqual([code for code, pressed, _ in self.key_payload(0) if pressed], [SUPER, ALT])

    async def test_modifiers_are_released_even_when_the_click_fails(self) -> None:
        self.native.handlers["mouse"] = NativeError("raw", name="PRL_ERR_IO_STOPPED")
        with self.assertRaisesRegex(ComputerError, "not running"):
            await self.service.click(UUID, 8, 9, modifiers=["ctrl"])
        # The failed click is followed by a best-effort "no buttons" event, then the key-up.
        self.assertEqual(self.native.ops, ["keys", "mouse", "mouse", "keys"])
        self.assertEqual(self.mouse_events(), [{"x": 8, "y": 9, "buttons": 0}])
        self.assertEqual(self.key_payload(1), [[CTRL, False, 15]])

    async def test_an_unknown_modifier_fails_before_any_input_is_sent(self) -> None:
        with self.assertRaises(ValueError):
            await self.service.click(UUID, 1, 1, modifiers=["ctrl", "hyper"])
        self.assertEqual(self.native.calls, [])

    async def test_click_tracks_the_cursor_and_clears_held_buttons(self) -> None:
        self.assertIsNone(self.service.cursor(UUID))
        await self.service.button(UUID, down=True, x=1, y=1)
        await self.service.click(UUID, 40, 50)
        self.assertEqual(self.service.cursor(UUID), (40, 50))
        self.assertEqual(self.service._held[UUID], 0)
        self.assertIsNone(self.service.cursor(OTHER))

    async def test_a_failed_click_does_not_move_the_tracked_cursor(self) -> None:
        await self.service.move(UUID, 5, 5)
        self.native.handlers["mouse"] = NativeError("worker died", kind="crash")
        with self.assertRaises(ComputerError):
            await self.service.click(UUID, 100, 100)
        self.assertEqual(self.service.cursor(UUID), (5, 5))


class MoveAndButtonTests(ServiceTestCase):
    async def test_move_sends_one_absolute_event(self) -> None:
        await self.service.move(UUID, 30, 40)
        self.assertEqual(self.mouse_events(), [{"x": 30, "y": 40, "buttons": 0}])
        self.assertEqual(self.service.cursor(UUID), (30, 40))

    async def test_button_down_and_up_track_the_held_buttons(self) -> None:
        await self.service.button(UUID, down=True, x=5, y=6)
        self.assertEqual(self.mouse_events(), [{"x": 5, "y": 6, "buttons": 1, "delay_ms": 20}])
        await self.service.button(UUID, button="right", down=True)
        self.assertEqual(self.mouse_events()[0]["buttons"], 3, "left and right are both held")
        self.assertEqual((self.mouse_events()[0]["x"], self.mouse_events()[0]["y"]), (5, 6), "the cursor stays where it was")
        await self.service.button(UUID, down=False)
        self.assertEqual(self.mouse_events()[0]["buttons"], 2)
        await self.service.button(UUID, button="right", down=False)
        self.assertEqual(self.mouse_events()[0]["buttons"], 0)
        self.assertEqual(self.service._held[UUID], 0)

    async def test_moving_while_a_button_is_held_is_a_drag(self) -> None:
        await self.service.button(UUID, down=True, x=1, y=1)
        await self.service.move(UUID, 70, 80)
        self.assertEqual(self.mouse_events(), [{"x": 70, "y": 80, "buttons": 1}])

    async def test_button_without_coordinates_uses_the_last_cursor(self) -> None:
        await self.service.move(UUID, 12, 34)
        await self.service.button(UUID, down=True)
        self.assertEqual((self.mouse_events()[0]["x"], self.mouse_events()[0]["y"]), (12, 34))
        await self.service.button(UUID, down=False)
        self.assertEqual(self.mouse_events(), [{"x": 12, "y": 34, "buttons": 0, "delay_ms": 20}])

    async def test_before_the_pointer_position_is_known_press_and_release_need_coordinates(self) -> None:
        for down in (True, False):
            with self.subTest(down=down):
                with self.assertRaisesRegex(ComputerError, "pass x and y"):
                    await self.service.button(UUID, down=down)
        self.assertEqual(self.native.calls, [], "the pointer is never sent to a guessed (0, 0)")
        await self.service.button(UUID, down=False, x=40, y=50)
        self.assertEqual(self.mouse_events(), [{"x": 40, "y": 50, "buttons": 0, "delay_ms": 20}])

    async def test_held_buttons_are_not_recorded_when_the_press_fails(self) -> None:
        self.native.handlers["mouse"] = NativeError("worker died", kind="crash")
        with self.assertRaises(ComputerError):
            await self.service.button(UUID, down=True, x=1, y=1)
        self.assertNotIn(UUID, self.service._held)

    async def test_vms_are_independent(self) -> None:
        await self.service.button(UUID, down=True, x=1, y=1)
        await self.service.move(OTHER, 9, 9)
        self.assertEqual(self.mouse_events(), [{"x": 9, "y": 9, "buttons": 0}])
        self.assertEqual(self.service.cursor(UUID), (1, 1))
        self.assertEqual(self.service.cursor(OTHER), (9, 9))


class DragTests(ServiceTestCase):
    async def test_a_drag_hovers_presses_moves_and_releases(self) -> None:
        await self.service.drag(UUID, [(10, 10), (210, 10)])
        events = self.mouse_events()
        self.assertEqual(events[0], {"x": 10, "y": 10, "buttons": 0, "delay_ms": 40}, "move to the start first")
        self.assertEqual(events[1], {"x": 10, "y": 10, "buttons": 1, "delay_ms": 90}, "press at the start")
        self.assertTrue(all(e["buttons"] == 1 for e in events[1:-1]), "the button stays down for the whole drag")
        self.assertEqual((events[-2]["x"], events[-2]["y"], events[-2]["buttons"]), (210, 10, 1), "arrive with the button down")
        self.assertEqual(events[-1], {"x": 210, "y": 10, "buttons": 0, "delay_ms": 20}, "release at the end")

    async def test_the_pointer_travels_monotonically_to_the_destination(self) -> None:
        await self.service.drag(UUID, [(10, 10), (410, 10)], duration_ms=500)
        xs = [e["x"] for e in self.mouse_events()]
        self.assertEqual(xs, sorted(xs))
        self.assertEqual((xs[0], xs[-1]), (10, 410))
        self.assertTrue(all(e["y"] == 10 for e in self.mouse_events()))
        self.assertGreater(len(set(xs)), 5, "intermediate positions, not a teleport")

    async def test_each_step_waits_roughly_duration_divided_by_steps(self) -> None:
        await self.service.drag(UUID, [(0, 0), (300, 0)], duration_ms=900)
        moves = self.mouse_events()[2:-2]
        delays = {e["delay_ms"] for e in moves}
        self.assertEqual(len(delays), 1)
        total = sum(e["delay_ms"] for e in moves)
        self.assertAlmostEqual(total, 900, delta=900 * 0.2)

    async def test_a_drag_never_goes_faster_than_five_ms_per_step(self) -> None:
        await self.service.drag(UUID, [(0, 0), (300, 0)], duration_ms=1)
        self.assertTrue(all(e["delay_ms"] >= 5 for e in self.mouse_events()[2:-2]))

    async def test_other_buttons_can_drag(self) -> None:
        await self.service.drag(UUID, [(0, 0), (50, 50)], button="right")
        events = self.mouse_events()
        self.assertEqual([e["buttons"] for e in events[1:-1]], [2] * (len(events) - 2))
        self.assertEqual(events[-1]["buttons"], 0)

    async def test_a_multi_point_drag_visits_every_waypoint(self) -> None:
        await self.service.drag(UUID, [(0, 0), (100, 0), (100, 100)])
        positions = [(e["x"], e["y"]) for e in self.mouse_events()]
        self.assertIn((100, 0), positions)
        self.assertEqual(positions[-1], (100, 100))

    async def test_a_drag_needs_two_points(self) -> None:
        for path in ([], [(1, 1)]):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ComputerError, "at least a start and an end"):
                    await self.service.drag(UUID, path)
        self.assertEqual(self.native.calls, [])

    async def test_modifiers_wrap_the_drag_and_are_released_on_failure(self) -> None:
        await self.service.drag(UUID, [(0, 0), (40, 40)], modifiers=["shift"])
        self.assertEqual(self.native.ops, ["keys", "mouse", "keys"])
        self.assertEqual(self.key_payload(1), [[SHIFT, False, 15]])
        self.native.handlers["mouse"] = NativeError("worker died", kind="crash")
        with self.assertRaises(ComputerError):
            await self.service.drag(UUID, [(0, 0), (40, 40)], modifiers=["ctrl", "alt"])
        self.assertEqual(self.native.ops[-4:], ["keys", "mouse", "mouse", "keys"])
        self.assertEqual(self.mouse_events(), [{"x": 40, "y": 40, "buttons": 0}], "the button is released where the drag ends")
        self.assertEqual(self.key_payload(-1), [[ALT, False, 15], [CTRL, False, 15]])

    async def test_a_drag_leaves_no_button_held(self) -> None:
        await self.service.button(UUID, down=True, x=0, y=0)
        await self.service.drag(UUID, [(0, 0), (40, 40)])
        self.assertEqual(self.service._held[UUID], 0)
        self.assertEqual(self.service.cursor(UUID), (40, 40))


class ScrollTests(ServiceTestCase):
    def scroll_steps(self) -> list[tuple[int, int]]:
        return [(e.get("scroll_y", 0), e.get("scroll_x", 0)) for e in self.mouse_events()[1:]]

    async def test_down_scrolls_with_negative_notches(self) -> None:
        await self.service.scroll(UUID, 100, 200, direction="down", amount=3)
        self.assertEqual(self.scroll_steps(), [(-1, 0)] * 3)

    async def test_up_scrolls_with_positive_notches(self) -> None:
        await self.service.scroll(UUID, 100, 200, direction="up", amount=2)
        self.assertEqual(self.scroll_steps(), [(1, 0)] * 2)

    async def test_right_and_left_use_the_horizontal_axis(self) -> None:
        await self.service.scroll(UUID, 1, 1, direction="right", amount=2)
        self.assertEqual(self.scroll_steps(), [(0, 1)] * 2)
        await self.service.scroll(UUID, 1, 1, direction="left", amount=4)
        self.assertEqual(self.scroll_steps(), [(0, -1)] * 4)

    async def test_the_default_is_three_notches_down(self) -> None:
        await self.service.scroll(UUID, 1, 1)
        self.assertEqual(self.scroll_steps(), [(-1, 0)] * 3)

    async def test_the_pointer_moves_to_the_target_before_the_first_notch(self) -> None:
        await self.service.scroll(UUID, 100, 200, amount=2)
        events = self.mouse_events()
        self.assertEqual(events[0], {"x": 100, "y": 200, "buttons": 0, "delay_ms": 30})
        self.assertNotIn("scroll_y", events[0])
        self.assertTrue(all((e["x"], e["y"]) == (100, 200) for e in events))
        self.assertEqual(self.service.cursor(UUID), (100, 200))

    async def test_each_notch_is_its_own_event(self) -> None:
        await self.service.scroll(UUID, 5, 5, direction="down", amount=7)
        self.assertEqual(len(self.mouse_events()), 1 + 7)
        self.assertTrue(all(e["delay_ms"] == 35 for e in self.mouse_events()[1:]))

    async def test_amount_is_limited_to_fifty_notches(self) -> None:
        await self.service.scroll(UUID, 5, 5, amount=500)
        self.assertEqual(len(self.mouse_events()), 1 + 50)

    async def test_amount_must_be_positive(self) -> None:
        for amount in (0, -3):
            with self.subTest(amount=amount):
                with self.assertRaisesRegex(ComputerError, "at least 1"):
                    await self.service.scroll(UUID, 1, 1, amount=amount)
        self.assertEqual(self.native.calls, [])

    async def test_a_held_button_stays_held_while_scrolling(self) -> None:
        await self.service.button(UUID, down=True, x=1, y=1)
        await self.service.scroll(UUID, 5, 5, amount=2)
        self.assertTrue(all(e["buttons"] == 1 for e in self.mouse_events()))
        self.assertEqual(self.service._held[UUID], 1)

    async def test_modifiers_wrap_the_scroll(self) -> None:
        await self.service.scroll(UUID, 5, 5, amount=1, modifiers=["ctrl"])
        self.assertEqual(self.native.ops, ["keys", "mouse", "keys"])
        self.assertEqual(self.key_payload(0), [[CTRL, True, 15]])
        self.assertEqual(self.key_payload(1), [[CTRL, False, 15]])


class RelativeMouseTests(ServiceTestCase):
    async def test_absolute_is_the_default(self) -> None:
        await self.service.click(UUID, 100, 50)
        self.assertTrue(all("x" in e and "mode" not in e for e in self.mouse_events()))

    async def test_relative_mode_sends_deltas_from_the_last_known_position(self) -> None:
        self.service.set_mouse_mode(UUID, "relative")
        await self.service.click(UUID, 100, 50)
        self.assertEqual(
            self.mouse_events(),
            [
                {"mode": "relative", "dx": 100, "dy": 50, "buttons": 0, "scroll_y": 0, "scroll_x": 0, "delay_ms": 25},
                {"mode": "relative", "dx": 0, "dy": 0, "buttons": 1, "scroll_y": 0, "scroll_x": 0, "delay_ms": 30},
                {"mode": "relative", "dx": 0, "dy": 0, "buttons": 0, "scroll_y": 0, "scroll_x": 0, "delay_ms": 0},
            ],
        )
        self.assertEqual(self.service.cursor(UUID), (100, 50))
        await self.service.click(UUID, 110, 40)
        self.assertEqual((self.mouse_events()[0]["dx"], self.mouse_events()[0]["dy"]), (10, -10))
        self.assertEqual(self.service.cursor(UUID), (110, 40))

    async def test_relative_deltas_sum_to_the_requested_displacement(self) -> None:
        self.service.set_mouse_mode(UUID, "relative")
        await self.service.move(UUID, 30, 30)
        await self.service.drag(UUID, [(30, 30), (230, 130)])
        total_dx = sum(e["dx"] for e in self.mouse_events())
        total_dy = sum(e["dy"] for e in self.mouse_events())
        self.assertEqual((total_dx, total_dy), (200, 100), "a drag's deltas add up to the path's net displacement")
        self.assertEqual(self.service.cursor(UUID), (230, 130))

    async def test_scroll_and_buttons_survive_the_conversion(self) -> None:
        self.service.set_mouse_mode(UUID, "relative")
        await self.service.scroll(UUID, 20, 30, direction="down", amount=2)
        events = self.mouse_events()
        self.assertEqual([e["scroll_y"] for e in events], [0, -1, -1])
        self.assertEqual((events[0]["dx"], events[0]["dy"]), (20, 30))
        self.assertTrue(all(e["mode"] == "relative" for e in events))

    async def test_the_mode_is_per_vm(self) -> None:
        self.service.set_mouse_mode(UUID, "relative")
        await self.service.move(OTHER, 5, 5)
        self.assertEqual(self.mouse_events(), [{"x": 5, "y": 5, "buttons": 0}])

    async def test_switching_back_to_absolute(self) -> None:
        self.service.set_mouse_mode(UUID, "relative")
        self.service.set_mouse_mode(UUID, "absolute")
        await self.service.move(UUID, 5, 5)
        self.assertEqual(self.mouse_events(), [{"x": 5, "y": 5, "buttons": 0}])

    async def test_unknown_modes_are_rejected(self) -> None:
        for mode in ("", "touch", "Relative", None):
            with self.subTest(mode=mode):
                with self.assertRaisesRegex(ValueError, "'absolute' or 'relative'"):
                    self.service.set_mouse_mode(UUID, mode)  # type: ignore[arg-type]

    async def test_a_failed_relative_move_does_not_advance_the_tracked_cursor(self) -> None:
        # The cursor is only committed after the worker accepted the move (it used to advance before the call).
        self.service.set_mouse_mode(UUID, "relative")
        await self.service.move(UUID, 10, 10)
        self.native.handlers["mouse"] = NativeError("worker died", kind="crash")
        with self.assertRaises(ComputerError):
            await self.service.move(UUID, 500, 400)
        self.assertEqual(self.service.cursor(UUID), (10, 10))
        self.native.handlers.pop("mouse")
        await self.service.move(UUID, 20, 15)
        self.assertEqual((self.mouse_events()[0]["dx"], self.mouse_events()[0]["dy"]), (10, 5), "deltas continue from the real position")


# ================================================================================================
# Keyboard
# ================================================================================================


class PressTests(ServiceTestCase):
    async def test_a_chord_is_pressed_in_order_and_released_in_reverse(self) -> None:
        sent = await self.service.press(UUID, ["ctrl+c"])
        self.assertEqual(sent, 4)
        self.assertEqual(
            self.key_payload(),
            [[CTRL, True, 40], [KEY_CODES["c"], True, 40], [KEY_CODES["c"], False, 40], [CTRL, False, 40]],
        )
        self.assertEqual(self.native.requests("keys")[0]["uuid"], UUID)

    async def test_several_chords_are_pressed_one_after_another(self) -> None:
        sent = await self.service.press(UUID, ["Tab", "Return"])
        self.assertEqual(sent, 4)
        self.assertEqual([(code, pressed) for code, pressed, _ in self.key_payload()],
                         [(KEY_CODES["tab"], True), (KEY_CODES["tab"], False), (36, True), (36, False)])

    async def test_repeat_repeats_the_whole_sequence(self) -> None:
        sent = await self.service.press(UUID, ["a", "b"], repeat=3)
        self.assertEqual(sent, 12)
        letters = [code for code, pressed, _ in self.key_payload() if pressed]
        self.assertEqual(letters, [KEY_CODES["a"], KEY_CODES["b"]] * 3)

    async def test_repeat_is_clamped_between_one_and_one_hundred(self) -> None:
        self.assertEqual(await self.service.press(UUID, ["a"], repeat=0), 2)
        self.assertEqual(await self.service.press(UUID, ["a"], repeat=-7), 2)
        self.assertEqual(await self.service.press(UUID, ["a"], repeat=1000), 200)

    async def test_long_sequences_are_sent_in_chunks(self) -> None:
        sent = await self.service.press(UUID, ["ctrl+c"], repeat=100)
        self.assertEqual(sent, 400)
        sizes = [len(kw["events"]) for kw in self.native.requests("keys")]
        self.assertEqual(sizes, [CHUNK_EVENTS, 400 - CHUNK_EVENTS])
        flat = [e for kw in self.native.requests("keys") for e in kw["events"]]
        self.assertEqual(len(flat), 400)

    async def test_delay_is_applied_to_every_event(self) -> None:
        await self.service.press(UUID, ["Return"], delay_ms=7)
        self.assertEqual({delay for _, _, delay in self.key_payload()}, {7})

    async def test_the_worker_timeout_grows_with_the_batch(self) -> None:
        await self.service.press(UUID, ["a"], delay_ms=1000)
        self.assertAlmostEqual(self.native.requests("keys")[0]["timeout"], 30 + 2 * 1.0)

    async def test_a_bad_chord_sends_nothing(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unknown key 'bogus'"):
            await self.service.press(UUID, ["a", "ctrl+bogus"])
        with self.assertRaises(ValueError):
            await self.service.press(UUID, [""])
        self.assertEqual(self.native.calls, [])

    async def test_worker_errors_are_explained(self) -> None:
        self.native.handlers["keys"] = NativeError("raw", name="PRL_ERR_IO_STOPPED")
        with self.assertRaisesRegex(ComputerError, "not running"):
            await self.service.press(UUID, ["a"])


class TypeKeysTests(ServiceTestCase):
    async def test_text_becomes_us_layout_keystrokes(self) -> None:
        sent = await self.service.type_keys(UUID, "Hi!")
        keys = KEY_CODES
        expected = [
            (SHIFT, True), (keys["h"], True), (keys["h"], False), (SHIFT, False),
            (keys["i"], True), (keys["i"], False),
            (SHIFT, True), (keys["1"], True), (keys["1"], False), (SHIFT, False),
        ]
        self.assertEqual(sent, len(expected))
        self.assertEqual([(code, pressed) for code, pressed, _ in self.key_payload()], expected)
        self.assertEqual({delay for _, _, delay in self.key_payload()}, {KEY_DELAY_MS})

    async def test_delay_is_configurable(self) -> None:
        await self.service.type_keys(UUID, "a", delay_ms=33)
        self.assertEqual({delay for _, _, delay in self.key_payload()}, {33})

    async def test_characters_without_a_us_key_are_rejected_and_listed(self) -> None:
        with self.assertRaises(ComputerError) as caught:
            await self.service.type_keys(UUID, "café 日本 é")
        message = str(caught.exception)
        self.assertIn("'é'", message)
        self.assertIn("'日'", message)
        self.assertIn("'本'", message)
        self.assertEqual(message.count("'é'"), 1, "each offending character is listed once")
        self.assertIn("method='paste'", message)
        self.assertEqual(self.native.calls, [], "nothing may be typed when part of the text cannot be")

    async def test_long_text_is_chunked(self) -> None:
        sent = await self.service.type_keys(UUID, "a" * 200)
        self.assertEqual(sent, 400)
        self.assertEqual([len(kw["events"]) for kw in self.native.requests("keys")], [CHUNK_EVENTS, 400 - CHUNK_EVENTS])

    async def test_empty_text_sends_nothing(self) -> None:
        self.assertEqual(await self.service.type_keys(UUID, ""), 0)
        self.assertEqual(self.native.calls, [])

    async def test_newline_presses_return_and_tab_presses_tab(self) -> None:
        await self.service.type_keys(UUID, "a\n\tb")
        codes = [code for code, pressed, _ in self.key_payload() if pressed]
        self.assertEqual(codes, [KEY_CODES["a"], 36, KEY_CODES["tab"], KEY_CODES["b"]])


class HoldTests(ServiceTestCase):
    async def test_keys_stay_down_for_the_duration_and_come_up_in_reverse(self) -> None:
        with mock.patch("parallels_mcp.computer.asyncio.sleep", new=mock.AsyncMock()) as sleep:
            await self.service.hold(UUID, ["ctrl", "shift"], 2.5)
        sleep.assert_awaited_once_with(2.5)
        self.assertEqual(self.native.ops, ["keys", "keys"])
        self.assertEqual(self.key_payload(0), [[CTRL, True, 15], [SHIFT, True, 15]])
        self.assertEqual(self.key_payload(1), [[SHIFT, False, 15], [CTRL, False, 15]])

    async def test_the_hold_is_limited_to_thirty_seconds_and_never_negative(self) -> None:
        with mock.patch("parallels_mcp.computer.asyncio.sleep", new=mock.AsyncMock()) as sleep:
            await self.service.hold(UUID, ["a"], 9999)
            await self.service.hold(UUID, ["a"], -4)
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [30.0, 0.0])

    async def test_keys_are_released_even_if_the_wait_is_interrupted(self) -> None:
        with mock.patch("parallels_mcp.computer.asyncio.sleep", new=mock.AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.service.hold(UUID, ["a"], 5)
        self.assertEqual(self.native.ops, ["keys", "keys"])
        self.assertEqual(self.key_payload(1), [[KEY_CODES["a"], False, 15]])

    async def test_keys_are_released_even_when_the_release_itself_is_cancelled(self) -> None:
        # anyio (the MCP SDK) cancels again at every await, so the key-up call can be cancelled too.
        calls = {"n": 0}

        def keys(kwargs: dict[str, Any]) -> Any:
            calls["n"] += 1
            if calls["n"] == 2:  # the key-up after the interrupted wait
                return asyncio.CancelledError()
            return (None, b"")

        self.native.handlers["keys"] = keys
        with mock.patch("parallels_mcp.computer.asyncio.sleep", new=mock.AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.service.hold(UUID, ["ctrl"], 5)
        self.assertEqual(self.native.ops, ["keys", "keys", "keys"], "a best-effort key-up follows the cancelled one")
        self.assertEqual(self.key_payload(2), [[CTRL, False, 5]])

    async def test_unknown_keys_fail_before_anything_is_pressed(self) -> None:
        with self.assertRaises(ValueError):
            await self.service.hold(UUID, ["a", "bogus"], 1)
        self.assertEqual(self.native.calls, [])



# ================================================================================================
# Error classification: a broken display link is not the same as a VM that is off
# ================================================================================================


class WrapTests(unittest.TestCase):
    def test_a_display_unavailable_error_is_a_computer_error(self) -> None:
        self.assertTrue(issubclass(DisplayUnavailableError, ComputerError))

    def test_the_not_running_error_names(self) -> None:
        self.assertEqual(NOT_RUNNING_ERRORS, {"PRL_ERR_IO_STOPPED", "PRL_ERR_DISP_VM_IS_NOT_STARTED", "PRL_ERR_DISP_VM_IS_NOT_RUNNING"})

    def test_sdk_and_internal_failures_mean_the_display_link_is_broken(self) -> None:
        for kind in ("sdk", "internal"):
            for name in (None, "", "PRL_ERR_SOMETHING_ELSE", "PRL_ERR_IO_NO_CONNECTION", "PRL_ERR_IO_UNKNOWN_VM_ID"):
                with self.subTest(kind=kind, name=name):
                    wrapped = _wrap(NativeError("link failed", kind=kind, name=name))
                    self.assertIsInstance(wrapped, DisplayUnavailableError)

    def test_a_vm_that_is_not_running_is_a_plain_error_whatever_the_kind(self) -> None:
        for kind in ("sdk", "internal", "timeout", "crash", "invalid", "unavailable"):
            for name in sorted(NOT_RUNNING_ERRORS):
                with self.subTest(kind=kind, name=name):
                    wrapped = _wrap(NativeError("raw", kind=kind, name=name))
                    self.assertIs(type(wrapped), ComputerError)
                    self.assertIn("not running", str(wrapped))

    def test_timeouts_crashes_and_bad_requests_are_plain_errors(self) -> None:
        for kind in ("timeout", "crash", "invalid", "unavailable", "something-new"):
            with self.subTest(kind=kind):
                wrapped = _wrap(NativeError("the message", kind=kind, name="PRL_ERR_SOMETHING_ELSE"))
                self.assertIs(type(wrapped), ComputerError)
                self.assertEqual(str(wrapped), "the message")

    def test_the_message_is_the_explanation_when_there_is_one(self) -> None:
        wrapped = _wrap(NativeError("raw", kind="sdk", name="PRL_ERR_IO_NO_CONNECTION"))
        self.assertIsInstance(wrapped, DisplayUnavailableError)
        self.assertIn("Lost the display connection", str(wrapped))
        self.assertEqual(str(_wrap(NativeError("raw words", kind="sdk", name="PRL_ERR_X"))), "raw words")

    def test_an_sdk_that_cannot_be_loaded_is_not_a_broken_link(self) -> None:
        """NativeUnavailableError carries kind 'unavailable' and has its own handling at every call site."""

        self.assertIs(type(_wrap(sdk_missing())), ComputerError)


class DisplayInfoErrorKindTests(ServiceTestCase):
    async def test_a_broken_link_is_reported_as_display_unavailable(self) -> None:
        self.native.handlers["display_info"] = link_down()
        with self.assertRaises(DisplayUnavailableError):
            await self.service.display_info(UUID)

    async def test_a_vm_that_is_off_is_a_plain_error(self) -> None:
        for name in sorted(NOT_RUNNING_ERRORS):
            with self.subTest(name=name):
                self.native.handlers["display_info"] = NativeError("raw", kind="sdk", name=name)
                with self.assertRaises(ComputerError) as caught:
                    await self.service.display_info(UUID)
                self.assertIs(type(caught.exception), ComputerError)

    async def test_timeouts_and_crashes_are_plain_errors(self) -> None:
        for kind in ("timeout", "crash", "invalid"):
            with self.subTest(kind=kind):
                self.native.handlers["display_info"] = NativeError("worker problem", kind=kind)
                with self.assertRaises(ComputerError) as caught:
                    await self.service.display_info(UUID)
                self.assertIs(type(caught.exception), ComputerError)
                self.assertEqual(str(caught.exception), "worker problem")


# ================================================================================================
# Geometry without the SDK display link: the size comes from prlctl capture
# ================================================================================================


class GeometryFallbackTests(ServiceTestCase):
    def use(self, failure, *, png: bytes | None = None, **kwargs: Any) -> FakePrlctl:
        self.native.handlers["display_info"] = lambda kw: failure()
        self.prlctl = FakePrlctl(png if png is not None else png_header(2560, 1600), **kwargs)
        self.service = self.make_service(prlctl_runner=self.prlctl)
        return self.prlctl

    async def test_an_unavailable_sdk_takes_the_size_from_a_prlctl_capture(self) -> None:
        prlctl = self.use(sdk_missing)
        geometry = await self.service.geometry(UUID)
        self.assertEqual((geometry.screen_width, geometry.screen_height), (2560, 1600))
        self.assertEqual((geometry.shot_width, geometry.shot_height), (1280, 800))
        self.assertEqual(len(prlctl.calls), 1)
        self.assertEqual(prlctl.calls[0][:3], ("capture", UUID, "--file"))
        self.assertEqual(prlctl.timeouts, [30.0])

    async def test_a_broken_display_link_does_the_same(self) -> None:
        prlctl = self.use(link_down, png=png_header(1920, 1080))
        geometry = await self.service.geometry(UUID)
        self.assertEqual((geometry.screen_width, geometry.screen_height, geometry.shot_width, geometry.shot_height), (1920, 1080, 1280, 720))
        self.assertEqual(len(prlctl.calls), 1)

    async def test_the_limit_override_applies(self) -> None:
        self.use(sdk_missing)
        geometry = await self.service.geometry(UUID, (640, 400))
        self.assertEqual((geometry.shot_width, geometry.shot_height), (640, 400))

    async def test_the_size_is_cached_so_repeated_lookups_do_not_capture_again(self) -> None:
        prlctl = self.use(sdk_missing)
        await self.service.geometry(UUID)
        await self.service.geometry(UUID, fresh=True)
        await self.service.geometry(UUID, (640, 400))
        self.assertEqual(len(prlctl.calls), 1)

    async def test_the_cached_size_is_visible_to_display_info_and_marked_as_a_fallback(self) -> None:
        self.use(sdk_missing)
        await self.service.geometry(UUID)
        info = await self.service.display_info(UUID)
        self.assertEqual(info, {"width": 2560, "height": 1600, "sliding_mouse": False, "fallback": True})
        self.assertEqual(len(self.native.requests("display_info")), 1, "the cached entry answers without asking the worker")

    async def test_an_old_cached_size_is_looked_up_again(self) -> None:
        prlctl = self.use(sdk_missing)
        await self.service.geometry(UUID)
        stamp, info = self.service._screen_cache[UUID]
        self.service._screen_cache[UUID] = (stamp - 5.0, info)
        await self.service.geometry(UUID)
        self.assertEqual(len(prlctl.calls), 2)

    async def test_each_vm_is_looked_up_separately(self) -> None:
        prlctl = self.use(sdk_missing)
        await self.service.geometry(UUID)
        await self.service.geometry(OTHER)
        self.assertEqual([call[1] for call in prlctl.calls], [UUID, OTHER])

    async def test_a_vm_that_is_off_is_not_looked_up_through_prlctl(self) -> None:
        for error in (
            NativeError("raw", kind="sdk", name="PRL_ERR_DISP_VM_IS_NOT_RUNNING"),
            NativeError("worker timed out", kind="timeout"),
            NativeError("worker died", kind="crash"),
        ):
            with self.subTest(kind=error.kind, name=error.name):
                self.native.handlers["display_info"] = error
                with self.assertRaises(ComputerError) as caught:
                    await self.service.geometry(UUID, fresh=True)  # the service's prlctl is forbidden
                self.assertIs(type(caught.exception), ComputerError)

    async def test_a_failing_prlctl_capture_is_raised(self) -> None:
        self.use(sdk_missing, returncode=1, stderr="Unable to perform the action: the VM is not running")
        with self.assertRaisesRegex(PrlCommandError, "not running"):
            await self.service.geometry(UUID)

    async def test_a_capture_that_is_not_a_png_is_rejected(self) -> None:
        self.use(sdk_missing, png=b"BM not a png at all")
        with self.assertRaisesRegex(ComputerError, "not a PNG"):
            await self.service.geometry(UUID)

    async def test_an_empty_screen_is_reported(self) -> None:
        self.use(sdk_missing, png=png_header(0, 0))
        with self.assertRaisesRegex(ComputerError, "empty screen"):
            await self.service.geometry(UUID)

    async def test_a_fresh_sdk_answer_in_the_cache_is_reused_without_a_capture(self) -> None:
        prlctl = self.use(sdk_missing)
        self.service._screen_cache[UUID] = (time.monotonic(), {"width": 1024, "height": 768})
        geometry = await self.service.geometry(UUID, fresh=True)
        self.assertEqual((geometry.screen_width, geometry.screen_height), (1024, 768))
        self.assertEqual(prlctl.calls, [])

    async def test_the_scratch_file_is_removed(self) -> None:
        prlctl = self.use(sdk_missing)
        await self.service.geometry(UUID)
        self.assertFalse(Path(prlctl.calls[0][3]).parent.exists())


class SdkUnavailableTests(ServiceTestCase):
    """The worker said the Parallels SDK cannot be loaded, so (like the real client) every call now raises."""

    def setUp(self) -> None:
        super().setUp()
        for op in ("display_info", "capture", "keys", "mouse"):
            self.native.handlers[op] = lambda kwargs: sdk_missing()
        self.png = png_header(1024, 768)
        self.prlctl = FakePrlctl(self.png)
        self.service = self.make_service(prlctl_runner=self.prlctl)

    async def test_keystrokes_still_work_through_prlctl(self) -> None:
        sent = await self.service.press(UUID, ["Return"], delay_ms=0)
        self.assertEqual(sent, 2)
        self.assertEqual(self.prlctl.calls, [("send-key-event", UUID, "-j")])

    async def test_mouse_input_explains_that_it_needs_the_sdk(self) -> None:
        with self.assertRaises(ComputerError) as caught:
            await self.service.click(UUID, 5, 5)
        message = str(caught.exception)
        self.assertIs(type(caught.exception), ComputerError)
        self.assertIn("Mouse input needs the Parallels Virtualization SDK", message)
        self.assertIn("The Parallels Virtualization SDK is not installed", message, "the reason is included")
        self.assertIn("Keyboard and screenshots still work", message)

    async def test_screenshots_fall_back_to_prlctl_when_the_sdk_cannot_be_loaded(self) -> None:
        # Fixed: a missing SDK used to fail every screenshot although the mouse error promises that they still work.
        shot = await self.service.screenshot(UUID)
        self.assertEqual(shot.data, self.png)
        self.assertEqual(shot.mime_type, "image/png")
        self.assertEqual(len(self.prlctl.calls), 1)

    async def test_zooming_without_the_sdk_says_so(self) -> None:
        with self.assertRaisesRegex(ComputerError, "Zooming needs"):
            await self.service.screenshot(UUID, region=[0, 0, 100, 100])
        self.assertEqual(self.prlctl.calls, [])

    async def test_the_settle_wait_gives_up_quietly(self) -> None:
        self.assertFalse(await self.service.wait_until_settled(UUID, timeout_s=0.05, interval_s=0.001, min_wait_s=0))


# ================================================================================================
# Mouse input errors
# ================================================================================================


class MouseErrorTests(ServiceTestCase):
    async def operations(self):
        """Every public mouse operation, as a callable taking the service."""

        return {
            "move": lambda s: s.move(UUID, 5, 5),
            "click": lambda s: s.click(UUID, 5, 5),
            "button": lambda s: s.button(UUID, down=True, x=5, y=5),
            "drag": lambda s: s.drag(UUID, [(0, 0), (30, 30)]),
            "scroll": lambda s: s.scroll(UUID, 5, 5, amount=1),
        }

    async def test_an_unavailable_sdk_gets_a_clear_message_from_every_operation(self) -> None:
        self.native.handlers["mouse"] = lambda kw: sdk_missing()
        for name, operation in (await self.operations()).items():
            with self.subTest(operation=name):
                with self.assertRaises(ComputerError) as caught:
                    await operation(self.service)
                self.assertIs(type(caught.exception), ComputerError)
                self.assertTrue(str(caught.exception).startswith("Mouse input needs the Parallels Virtualization SDK"))
                self.assertIn("(The Parallels Virtualization SDK is not installed)", str(caught.exception))
                self.assertIsInstance(caught.exception.__cause__, NativeUnavailableError)

    async def test_a_broken_display_link_suggests_the_keyboard_instead(self) -> None:
        self.native.handlers["mouse"] = lambda kw: link_down()
        for name, operation in (await self.operations()).items():
            with self.subTest(operation=name):
                with self.assertRaises(ComputerError) as caught:
                    await operation(self.service)
                message = str(caught.exception)
                self.assertIs(type(caught.exception), ComputerError, "the plain class, so callers do not try the CLI fallbacks")
                self.assertTrue(message.startswith("Mouse input is not available for this VM through Parallels"))
                self.assertIn("(Could not connect to the VM display)", message)
                self.assertIn("vm_key", message)
                self.assertIn("vm_run", message)

    async def test_a_broken_link_explanation_is_included_when_there_is_one(self) -> None:
        self.native.handlers["mouse"] = NativeError("raw", kind="sdk", name="PRL_ERR_IO_NO_CONNECTION")
        with self.assertRaisesRegex(ComputerError, r"Mouse input is not available.*Lost the display connection"):
            await self.service.click(UUID, 1, 1)

    async def test_a_vm_that_is_off_keeps_the_plain_explanation(self) -> None:
        for name in sorted(NOT_RUNNING_ERRORS):
            with self.subTest(name=name):
                self.native.handlers["mouse"] = NativeError("raw", kind="sdk", name=name)
                with self.assertRaises(ComputerError) as caught:
                    await self.service.click(UUID, 1, 1)
                self.assertIs(type(caught.exception), ComputerError)
                self.assertIn("not running", str(caught.exception))
                self.assertNotIn("Mouse input", str(caught.exception))

    async def test_timeouts_crashes_and_bad_requests_keep_their_own_message(self) -> None:
        for kind in ("timeout", "crash", "invalid"):
            with self.subTest(kind=kind):
                self.native.handlers["mouse"] = NativeError(f"worker {kind}", kind=kind)
                with self.assertRaises(ComputerError) as caught:
                    await self.service.click(UUID, 1, 1)
                self.assertEqual(str(caught.exception), f"worker {kind}")

    async def test_modifiers_are_still_released_when_the_sdk_is_unavailable(self) -> None:
        self.native.handlers["mouse"] = lambda kw: sdk_missing()
        with self.assertRaises(ComputerError):
            await self.service.click(UUID, 1, 1, modifiers=["ctrl"])
        self.assertEqual(self.native.ops, ["keys", "mouse", "mouse", "keys"])
        self.assertEqual(self.key_payload(1), [[CTRL, False, 15]])

    async def test_a_failed_key_batch_releases_every_key_it_may_have_pressed(self) -> None:
        self.native.handlers["keys"] = NativeError("worker died", kind="crash")
        with self.assertRaises(ComputerError):
            await self.service.press(UUID, ["ctrl+shift+t"])
        first, release = self.native.requests("keys")
        self.assertEqual(release["events"], [[code, False, 5] for code in sorted({CTRL, SHIFT, KEY_CODES["t"]})])

    async def test_a_modifier_pressed_in_an_earlier_chunk_is_released_too(self) -> None:
        from parallels_mcp.computer import CHUNK_EVENTS

        failures = iter([None, NativeError("worker died", kind="crash")])

        def second_chunk_fails(kwargs: dict[str, Any]) -> Any:
            if len(kwargs["events"]) and all(not pressed for _, pressed, _ in kwargs["events"]) and kwargs["events"][0][2] == 5:
                return (None, b"")  # the release itself
            outcome = next(failures)
            return outcome if outcome is not None else (None, b"")

        self.native.handlers["keys"] = second_chunk_fails
        text = "a" * (CHUNK_EVENTS // 2 - 1) + "A"  # shift goes down at the end of the first chunk
        with self.assertRaises(ComputerError):
            await self.service.type_keys(UUID, text)
        release = self.native.requests("keys")[-1]["events"]
        self.assertIn([SHIFT, False, 5], release)

    async def test_an_explicitly_held_button_is_not_released_when_a_move_fails(self) -> None:
        await self.service.button(UUID, down=True, x=5, y=5)
        self.native.handlers["mouse"] = NativeError("worker died", kind="crash")
        with self.assertRaises(ComputerError):
            await self.service.move(UUID, 50, 50)
        self.assertEqual(len(self.native.requests("mouse")), 2, "no release event: the agent asked to hold it")

    async def test_a_failed_move_leaves_the_tracked_cursor_alone(self) -> None:
        await self.service.move(UUID, 3, 4)
        self.native.handlers["mouse"] = lambda kw: link_down()
        with self.assertRaises(ComputerError):
            await self.service.move(UUID, 300, 400)
        self.assertEqual(self.service.cursor(UUID), (3, 4))


# ================================================================================================
# Keystrokes without the SDK: one `prlctl send-key-event -j` call per chunk
# ================================================================================================


class KeysFallbackTests(ServiceTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.native.handlers["keys"] = lambda kwargs: sdk_missing()
        self.prlctl = FakePrlctl()
        self.service = self.make_service(prlctl_runner=self.prlctl)

    def sent(self, call: int = -1) -> list[dict[str, Any]]:
        return json.loads(self.prlctl.stdins[call])

    async def test_a_chord_goes_out_as_one_json_call(self) -> None:
        sent = await self.service.press(UUID, ["ctrl+c"], delay_ms=7)
        self.assertEqual(sent, 4)
        self.assertEqual(self.prlctl.calls, [("send-key-event", UUID, "-j")])
        self.assertEqual(
            self.sent(),
            [
                {"key": CTRL, "event": "press", "delay": 7},
                {"key": KEY_CODES["c"], "event": "press", "delay": 7},
                {"key": KEY_CODES["c"], "event": "release", "delay": 7},
                {"key": CTRL, "event": "release", "delay": 7},
            ],
        )

    async def test_the_command_timeout_grows_with_the_batch(self) -> None:
        await self.service.press(UUID, ["a"], delay_ms=1000)
        self.assertAlmostEqual(self.prlctl.timeouts[0], 30.0 + 2 * 1000 / 1000)

    async def test_a_zero_delay_is_sent_as_one_millisecond(self) -> None:
        await self.service.press(UUID, ["a"], delay_ms=0)
        self.assertEqual({event["delay"] for event in self.sent()}, {1})
        self.assertAlmostEqual(self.prlctl.timeouts[0], 30.0 + 2 * 1 / 1000)

    async def test_long_sequences_are_sent_in_chunks_one_call_each(self) -> None:
        sent = await self.service.press(UUID, ["ctrl+c"], repeat=100, delay_ms=1)
        self.assertEqual(sent, 400)
        self.assertEqual([len(json.loads(stdin)) for stdin in self.prlctl.stdins], [CHUNK_EVENTS, 400 - CHUNK_EVENTS])
        self.assertEqual(len(self.prlctl.calls), 2)

    async def test_typed_text_uses_the_same_path(self) -> None:
        sent = await self.service.type_keys(UUID, "Hi", delay_ms=3)
        self.assertEqual(sent, 6)
        self.assertEqual(
            [(e["key"], e["event"]) for e in self.sent()],
            [(SHIFT, "press"), (KEY_CODES["h"], "press"), (KEY_CODES["h"], "release"), (SHIFT, "release"),
             (KEY_CODES["i"], "press"), (KEY_CODES["i"], "release")],
        )

    async def test_holding_keys_presses_and_releases_through_prlctl(self) -> None:
        with mock.patch("parallels_mcp.computer.asyncio.sleep", new=mock.AsyncMock()):
            await self.service.hold(UUID, ["ctrl", "shift"], 1)
        self.assertEqual(len(self.prlctl.calls), 2)
        self.assertEqual([(e["key"], e["event"]) for e in self.sent(0)], [(CTRL, "press"), (SHIFT, "press")])
        self.assertEqual([(e["key"], e["event"]) for e in self.sent(1)], [(SHIFT, "release"), (CTRL, "release")])

    async def test_click_modifiers_use_the_fallback_while_the_mouse_uses_the_sdk(self) -> None:
        await self.service.click(UUID, 4, 4, modifiers=["ctrl"])
        self.assertEqual(self.native.ops, ["keys", "mouse", "keys"])
        self.assertEqual([[(e["key"], e["event"]) for e in json.loads(s)] for s in self.prlctl.stdins],
                         [[(CTRL, "press")], [(CTRL, "release")]])

    async def test_a_broken_display_link_falls_back_too(self) -> None:
        self.native.handlers["keys"] = lambda kwargs: link_down()
        await self.service.press(UUID, ["Return"], delay_ms=1)
        self.assertEqual(self.prlctl.calls, [("send-key-event", UUID, "-j")])
        self.assertEqual([e["event"] for e in self.sent()], ["press", "release"])

    async def test_only_the_chunk_the_sdk_could_not_send_falls_back(self) -> None:
        answers = iter([(None, b""), sdk_missing()])
        self.native.handlers["keys"] = lambda kwargs: next(answers)
        sent = await self.service.press(UUID, ["ctrl+c"], repeat=100, delay_ms=1)
        self.assertEqual(sent, 400)
        self.assertEqual(len(self.native.requests("keys")), 2)
        self.assertEqual([len(json.loads(stdin)) for stdin in self.prlctl.stdins], [400 - CHUNK_EVENTS])

    async def test_errors_that_are_not_a_broken_link_are_raised_not_worked_around(self) -> None:
        cases = [
            NativeError("raw", kind="sdk", name="PRL_ERR_IO_STOPPED"),
            NativeError("raw", kind="internal", name="PRL_ERR_DISP_VM_IS_NOT_RUNNING"),
            NativeError("worker timed out", kind="timeout"),
            NativeError("worker died", kind="crash"),
            NativeError("TypeError: bad", kind="invalid"),
        ]
        for error in cases:
            with self.subTest(kind=error.kind, name=error.name):
                self.native.handlers["keys"] = error
                with self.assertRaises(ComputerError) as caught:
                    await self.service.press(UUID, ["a"])
                self.assertIs(type(caught.exception), ComputerError)
        self.assertEqual(self.prlctl.calls, [], "no CLI fallback for those")

    async def test_a_prlctl_failure_is_raised_with_its_output(self) -> None:
        self.prlctl = FakePrlctl(returncode=1, stderr="Unable to send the key event: the VM is stopped")
        service = self.make_service(prlctl_runner=self.prlctl)
        with self.assertRaises(PrlCommandError) as caught:
            await service.press(UUID, ["ctrl+c"], repeat=100, delay_ms=1)
        self.assertIn("the VM is stopped", str(caught.exception))
        # Later chunks are not attempted; only a best-effort key-up for what may be held follows.
        self.assertEqual(len(self.prlctl.calls), 2)
        self.assertEqual({e["event"] for e in self.sent(1)}, {"release"})

    async def test_the_json_is_valid_for_every_key_the_module_knows(self) -> None:
        names = ["Return", "Escape", "F12", "Page_Down", "super+space", "ctrl+alt+Delete", "+"]
        await self.service.press(UUID, names, delay_ms=2)
        events = self.sent()
        self.assertTrue(all(isinstance(e["key"], int) and e["event"] in {"press", "release"} and e["delay"] == 2 for e in events))
        self.assertEqual(sum(e["event"] == "press" for e in events), sum(e["event"] == "release" for e in events))


# ================================================================================================
# Black-frame detection (BMP captures)
# ================================================================================================


def make_bmp(rows: list[list[tuple[int, int, int]]], *, bpp: int = 24, top_down: bool = False) -> bytes:
    """An uncompressed BMP of (r, g, b) rows given top to bottom."""

    height, width, step = len(rows), len(rows[0]), bpp // 8
    stride = (width * step + 3) & ~3
    stored = rows if top_down else list(reversed(rows))
    data = b""
    for row in stored:
        line = b"".join(bytes((b, g, r)) + (b"\xff" if bpp == 32 else b"") for r, g, b in row)
        data += line + b"\x00" * (stride - len(line))
    header = b"BM" + struct.pack("<IHHI", 54 + len(data), 0, 0, 54)
    dib = struct.pack("<IiiHHIIiiII", 40, width, -height if top_down else height, 1, bpp, 0, len(data), 2835, 2835, 0, 0)
    return header + dib + data


BLACK, WHITE = (0, 0, 0), (255, 255, 255)


def bmp_with_black(count: int, total: int = 100, **kwargs: Any) -> bytes:
    """A 10x10 (or total-pixel) BMP in which exactly ``count`` pixels are black."""

    width = 10
    pixels = [BLACK] * count + [WHITE] * (total - count)
    return make_bmp([pixels[i : i + width] for i in range(0, total, width)], **kwargs)


class BmpBlackFractionTests(unittest.TestCase):
    def test_all_black_and_no_black(self) -> None:
        self.assertEqual(bmp_black_fraction(bmp_with_black(100)), 1.0)
        self.assertEqual(bmp_black_fraction(bmp_with_black(0)), 0.0)

    def test_the_fraction_is_black_pixels_over_all_pixels(self) -> None:
        for count in (1, 7, 25, 50, 99):
            with self.subTest(black=count):
                self.assertEqual(bmp_black_fraction(bmp_with_black(count)), count / 100)

    def test_only_nearly_black_pixels_count(self) -> None:
        rows = [[(3, 3, 3), (4, 0, 0), (0, 4, 0), (0, 0, 4), (0, 0, 0), (255, 255, 255)]]
        self.assertEqual(bmp_black_fraction(make_bmp(rows)), 2 / 6, "3,3,3 and 0,0,0 are black; a single channel at 4 is not")

    def test_32_bit_images_work_and_alpha_is_ignored(self) -> None:
        self.assertEqual(bmp_black_fraction(bmp_with_black(30, bpp=32)), 0.3)

    def test_rows_stored_top_down_are_read_the_same(self) -> None:
        self.assertEqual(bmp_black_fraction(bmp_with_black(40, top_down=True)), 0.4)

    def test_row_padding_is_not_counted_as_black(self) -> None:
        rows = [[WHITE, WHITE, WHITE] for _ in range(4)]  # 3 px * 3 bytes = 9 bytes: padded to 12 with zero bytes
        self.assertEqual(bmp_black_fraction(make_bmp(rows)), 0.0)
        rows[0][0] = BLACK
        self.assertEqual(bmp_black_fraction(make_bmp(rows)), 1 / 12)

    def test_odd_widths_and_heights(self) -> None:
        for width, height in ((1, 1), (5, 3), (7, 11), (160, 120)):
            with self.subTest(size=(width, height)):
                rows = [[BLACK if (x + y) % 2 == 0 else WHITE for x in range(width)] for y in range(height)]
                expected = sum((x + y) % 2 == 0 for y in range(height) for x in range(width)) / (width * height)
                self.assertEqual(bmp_black_fraction(make_bmp(rows)), expected)

    def test_things_that_are_not_bmps_are_rejected(self) -> None:
        for data in (b"", b"BM", b"\x89PNG\r\n\x1a\n" + b"\x00" * 60, b"BM" + b"\x00" * 20):
            with self.subTest(data=data[:6]):
                with self.assertRaisesRegex(ValueError, "not a BMP"):
                    bmp_black_fraction(data)

    def test_other_bit_depths_are_rejected(self) -> None:
        data = bytearray(bmp_with_black(10))
        for depth in (1, 8, 16):
            data[28:30] = struct.pack("<H", depth)
            with self.subTest(depth=depth):
                with self.assertRaisesRegex(ValueError, f"unsupported BMP depth {depth}"):
                    bmp_black_fraction(bytes(data))

    def test_a_truncated_image_counts_the_missing_pixels_as_not_black(self) -> None:
        data = bmp_with_black(100)
        stride = 32  # 10 pixels * 3 bytes, padded to a multiple of 4
        self.assertEqual(bmp_black_fraction(data[: 54 + 4 * stride]), 40 / 100, "only 4 of the 10 rows survive")


class BlackFractionTests(ServiceTestCase):
    async def test_the_capture_asks_for_a_tiny_bmp(self) -> None:
        self.native.blob = bmp_with_black(25)
        fraction = await self.service.black_fraction(UUID)
        self.assertEqual(fraction, 0.25)
        self.assertEqual(
            self.native.requests("capture")[0],
            {"uuid": UUID, "format": "bmp", "quality": -1, "region": [0, 0, 0, 0], "scale_to": [160, 120], "timeout": 20},
        )

    async def test_a_capture_that_is_not_a_bmp_is_a_value_error(self) -> None:
        self.native.blob = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
        with self.assertRaises(ValueError):
            await self.service.black_fraction(UUID)

    async def test_worker_errors_propagate(self) -> None:
        self.native.handlers["capture"] = NativeError("worker died", kind="crash")
        with self.assertRaises(NativeError):
            await self.service.black_fraction(UUID)


class CompleteFrameTests(ServiceTestCase):
    """wait_for_complete_frame sleeps 0.4 s between checks; these tests shorten that wait."""

    def setUp(self) -> None:
        super().setUp()
        real_sleep = asyncio.sleep

        async def fast_sleep(delay: float, *args: Any, **kwargs: Any) -> None:
            await real_sleep(0.0005)

        patcher = mock.patch("parallels_mcp.computer.asyncio.sleep", new=fast_sleep)
        patcher.start()
        self.addCleanup(patcher.stop)

    def frames(self, *counts: int, total: int = 100) -> None:
        """Successive captures with this many black pixels out of ``total``; the last one repeats."""

        sequence = iter(counts)
        last = counts[-1]
        self.native.handlers["capture"] = lambda kw: (None, bmp_with_black(next(sequence, last), total))

    @property
    def captures(self) -> int:
        return len(self.native.requests("capture"))

    async def test_a_complete_frame_returns_at_once(self) -> None:
        self.frames(5)
        self.assertEqual(await self.service.wait_for_complete_frame(UUID), 0.05)
        self.assertEqual(self.captures, 1)

    async def test_a_frame_exactly_at_the_threshold_is_accepted(self) -> None:
        self.frames(12)
        self.assertEqual(await self.service.wait_for_complete_frame(UUID, threshold=0.12), 0.12)
        self.assertEqual(self.captures, 1)

    async def test_it_waits_for_a_black_region_to_fill_in(self) -> None:
        self.frames(60, 40, 5)
        self.assertEqual(await self.service.wait_for_complete_frame(UUID), 0.05)
        self.assertEqual(self.captures, 3)

    async def test_a_screen_that_stays_dark_is_returned_once_it_holds_steady(self) -> None:
        self.frames(50)
        self.assertEqual(await self.service.wait_for_complete_frame(UUID, timeout_s=30), 0.5)
        self.assertEqual(self.captures, 4, "the first look plus three steady re-checks")

    async def test_a_change_restarts_the_steady_count(self) -> None:
        self.frames(50, 50, 60)
        self.assertEqual(await self.service.wait_for_complete_frame(UUID, timeout_s=30), 0.6)
        self.assertEqual(self.captures, 6)

    async def test_wobbles_under_half_a_percent_still_count_as_steady(self) -> None:
        self.frames(500, 501, 500, 502, total=1000)  # each step is 0.1-0.2 % of the picture
        self.assertEqual(await self.service.wait_for_complete_frame(UUID, timeout_s=30), 0.502)
        self.assertEqual(self.captures, 4)

    async def test_a_change_of_half_a_percent_or_more_is_not_steady(self) -> None:
        self.frames(500, 510, 510, 510, 510, total=1000)
        self.assertEqual(await self.service.wait_for_complete_frame(UUID, timeout_s=30), 0.51)
        self.assertEqual(self.captures, 5, "the 1 % jump restarted the count")

    async def test_it_gives_up_at_the_timeout_and_reports_the_darkest_state_it_saw_last(self) -> None:
        self.frames(50)
        self.assertEqual(await self.service.wait_for_complete_frame(UUID, timeout_s=0.0), 0.5)
        self.assertEqual(self.captures, 1)

    async def test_a_custom_threshold(self) -> None:
        self.frames(50)
        self.assertEqual(await self.service.wait_for_complete_frame(UUID, threshold=0.6), 0.5)
        self.assertEqual(self.captures, 1)

    async def test_a_failing_first_capture_means_nothing_to_wait_for(self) -> None:
        for error in (NativeError("worker died", kind="crash"), sdk_missing(), ComputerError("no display")):
            with self.subTest(error=type(error).__name__):
                self.native.handlers["capture"] = error
                self.assertEqual(await self.service.wait_for_complete_frame(UUID), 0.0)

    async def test_a_capture_that_is_not_a_bmp_means_nothing_to_wait_for(self) -> None:
        self.native.blob = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
        self.assertEqual(await self.service.wait_for_complete_frame(UUID), 0.0)

    async def test_an_error_while_waiting_returns_the_last_reading(self) -> None:
        answers = iter([(None, bmp_with_black(50)), NativeError("worker died", kind="crash")])
        self.native.handlers["capture"] = lambda kw: next(answers)
        self.assertEqual(await self.service.wait_for_complete_frame(UUID, timeout_s=30), 0.5)
        self.assertEqual(self.captures, 2)


if __name__ == "__main__":
    unittest.main()
