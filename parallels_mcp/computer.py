"""Screen, mouse and keyboard control of a Parallels VM, for computer-use agents.

Coordinates: tools speak in *screenshot space*, the pixel grid of the (scaled)
screenshots agents receive. ``Geometry`` converts to the guest framebuffer. The
scale is a pure function of the guest resolution and the configured maximum, so a
click maps correctly even from a different process than the one that took the
screenshot, as long as the guest resolution has not changed in between.

Input goes through the Parallels SDK (see :mod:`parallels_mcp.native`), i.e. the
VM's own virtual keyboard and mouse. Nothing touches the Mac's cursor or needs
Accessibility or Screen Recording permission on the host.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
import tempfile
import time
from typing import Any, Iterable, Literal, Sequence

from .keys import KEY_CODES, KeyEvent, chord_events, normalize_key, text_events, untypeable_chars
from .native import NativeClient, NativeError, NativeUnavailableError
from .prl import CommandResult, PrlCommandError, PrlError, run_argv, run_prlctl

MouseButton = Literal["left", "right", "middle", "back", "forward"]
BUTTON_BITS = {"left": 1, "right": 2, "middle": 4, "back": 8, "forward": 16}

DEFAULT_MAX_WIDTH = 1280
DEFAULT_MAX_HEIGHT = 800
KEY_DELAY_MS = 12
CLICK_GAP_MS = 70
CHUNK_EVENTS = 240
# vm_wait polls OCR about once a second, and each poll is one capture here
# (the extra frames inside a steady screenshot are not). 90 sits above that
# 60/minute poll. It is not a setting an agent can raise.
CAPTURES_PER_MINUTE = 90
CAPTURE_WINDOW_S = 60.0


class ComputerError(RuntimeError):
    """A screen or input operation could not be performed."""


class CaptureRateError(ComputerError):
    """This VM has been screen-captured too many times in the last minute."""


class DisplayUnavailableError(ComputerError):
    """The SDK display link to this VM failed for a reason other than the VM being off.

    Screenshots and keystrokes then fall back to ``prlctl capture`` and
    ``prlctl send-key-event``; mouse input has no CLI equivalent.
    """


NOT_RUNNING_ERRORS = {"PRL_ERR_IO_STOPPED", "PRL_ERR_DISP_VM_IS_NOT_STARTED", "PRL_ERR_DISP_VM_IS_NOT_RUNNING"}


def _wrap(exc: NativeError) -> ComputerError:
    if exc.kind in {"sdk", "internal"} and (exc.name or "") not in NOT_RUNNING_ERRORS:
        return DisplayUnavailableError(_explain(exc))
    return ComputerError(_explain(exc))


@dataclass(frozen=True, slots=True)
class Geometry:
    """Guest framebuffer size and the screenshot grid agents work in."""

    screen_width: int
    screen_height: int
    shot_width: int
    shot_height: int

    @property
    def scale(self) -> float:
        return self.shot_width / self.screen_width if self.screen_width else 1.0

    @classmethod
    def fit(cls, screen_width: int, screen_height: int, max_width: int, max_height: int) -> "Geometry":
        if screen_width <= 0 or screen_height <= 0:
            raise ComputerError("The VM reported an empty screen; is it still booting?")
        scale = min(1.0, max_width / screen_width, max_height / screen_height)
        return cls(
            screen_width,
            screen_height,
            max(1, int(round(screen_width * scale))),
            max(1, int(round(screen_height * scale))),
        )

    def require_on_grid(self, x: float, y: float) -> None:
        """Reject a coordinate that is not on the screenshot the agent is looking at.

        Callers used to clamp those to the edge, so a click at (9999, 9999) landed
        in the corner and looked successful.
        """

        fx, fy = float(x), float(y)
        # The far edge is exclusive: x == width is the pixel after the last column.
        if 0 <= fx < self.shot_width and 0 <= fy < self.shot_height:
            return
        raise ComputerError(
            f"({x:g}, {y:g}) is outside the screenshot grid. "
            f"The grid is {self.shot_width}×{self.shot_height} from your last screenshot."
        )

    def to_screen(self, x: float, y: float) -> tuple[int, int]:
        """Screenshot pixel -> guest pixel (clamped to the screen)."""

        sx = int(round(float(x) * self.screen_width / self.shot_width))
        sy = int(round(float(y) * self.screen_height / self.shot_height))
        return min(max(sx, 0), self.screen_width - 1), min(max(sy, 0), self.screen_height - 1)

    def edge_to_screen(self, x: float, y: float) -> tuple[int, int]:
        """Like to_screen, for an exclusive far edge: clamps to the size, not size - 1."""

        sx = int(round(float(x) * self.screen_width / self.shot_width))
        sy = int(round(float(y) * self.screen_height / self.shot_height))
        return min(max(sx, 0), self.screen_width), min(max(sy, 0), self.screen_height)

    def to_shot(self, x: float, y: float) -> tuple[int, int]:
        return (
            int(round(float(x) * self.shot_width / self.screen_width)),
            int(round(float(y) * self.shot_height / self.screen_height)),
        )

    def describe(self) -> dict[str, Any]:
        return {
            "screenshot_size": [self.shot_width, self.shot_height],
            "screen_size": [self.screen_width, self.screen_height],
            "scale": round(self.scale, 6),
        }


@dataclass(frozen=True, slots=True)
class Shot:
    data: bytes
    mime_type: str
    geometry: Geometry
    region: tuple[int, int, int, int] | None  # guest pixels, when zoomed
    image_size: tuple[int, int]
    captured_at: float


class ComputerService:
    """Per-process screen/input engine. One instance serves every VM."""

    def __init__(
        self,
        native: NativeClient | None = None,
        *,
        prlctl_runner=run_prlctl,
        max_size: tuple[int, int] = (DEFAULT_MAX_WIDTH, DEFAULT_MAX_HEIGHT),
    ) -> None:
        self._native = native or NativeClient()
        self._prlctl = prlctl_runner
        self._max_size = max_size
        self._screen_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._cursor: dict[str, tuple[int, int]] = {}
        self._held: dict[str, int] = {}  # buttons currently held down, per VM
        self._mouse_mode: dict[str, str] = {}
        self._grid: dict[str, Geometry] = {}  # grid of the last full screenshot an agent was shown
        self._captures: dict[str, list[float]] = {}

    @property
    def native(self) -> NativeClient:
        return self._native

    def set_max_size(self, width: int, height: int) -> None:
        self._max_size = (max(200, int(width)), max(200, int(height)))

    # -- geometry -------------------------------------------------------------------

    async def display_info(self, uuid: str, *, fresh: bool = False) -> dict[str, Any]:
        cached = self._screen_cache.get(uuid)
        if cached and not fresh and time.monotonic() - cached[0] < 1.5:
            return cached[1]
        try:
            info, _ = await self._native.call("display_info", uuid=uuid, timeout=20)
        except NativeUnavailableError:
            raise
        except NativeError as exc:
            raise _wrap(exc) from exc
        self._screen_cache[uuid] = (time.monotonic(), info)
        return info

    async def geometry(
        self, uuid: str, max_size: tuple[int, int] | None = None, *, fresh: bool = False, agent_grid: bool = False
    ) -> Geometry:
        """The screenshot grid for ``uuid``.

        ``agent_grid``: prefer the grid of the last full screenshot shown to an agent
        (it may have asked for a smaller one), as long as the screen size is unchanged,
        so coordinates read off that image land where the agent expects.
        """

        try:
            info = await self.display_info(uuid, fresh=fresh)
        except (NativeUnavailableError, DisplayUnavailableError):
            info = await self._fallback_size(uuid)
        width, height = max_size or self._max_size
        fitted = Geometry.fit(int(info["width"]), int(info["height"]), width, height)
        if agent_grid:
            last = self._grid.get(uuid)
            if last and (last.screen_width, last.screen_height) == (fitted.screen_width, fitted.screen_height):
                return last
        return fitted

    def forget(self, uuid: str) -> None:
        """Drop what this service knows about a VM's screen and pointer (after a restart or a
        revert the guest's pointer, held buttons and resolution start over)."""

        for table in (self._cursor, self._held, self._grid, self._screen_cache):
            table.pop(uuid, None)

    def remember_grid(self, uuid: str, geometry: Geometry) -> None:
        """Record the grid of a full screenshot an agent was just shown."""

        self._grid[uuid] = geometry

    async def _fallback_size(self, uuid: str) -> dict[str, Any]:
        """Screen size from ``prlctl capture`` when the SDK display link is unavailable."""

        cached = self._screen_cache.get(uuid)
        if cached and time.monotonic() - cached[0] < 1.5:
            return cached[1]
        with tempfile.TemporaryDirectory(prefix="pmcp-") as tmp:
            path = Path(tmp) / "screen.png"
            result = await self._prlctl("capture", uuid, "--file", str(path), timeout=30.0)
            if not result.ok:
                raise PrlCommandError(result)
            width, height = _png_size(path.read_bytes())
        info = {"width": width, "height": height, "sliding_mouse": False, "fallback": True}
        self._screen_cache[uuid] = (time.monotonic(), info)
        return info

    # -- screenshots ----------------------------------------------------------------

    def note_capture(self, uuid: str, *, now: float | None = None) -> None:
        """Count one agent-facing screen capture. Raises when this VM is over the cap.

        Internal settle frames and the app's own preview do not call this.
        There is no parameter or setting that raises the cap.
        """

        moment = time.monotonic() if now is None else now
        recent = [stamp for stamp in self._captures.get(uuid, []) if moment - stamp < CAPTURE_WINDOW_S]
        if len(recent) >= CAPTURES_PER_MINUTE:
            self._captures[uuid] = recent
            raise CaptureRateError(
                f"Too many screen captures for this VM ({CAPTURES_PER_MINUTE} in the last minute). "
                "Slow down and use vm_run or vm_act instead of polling the screen."
            )
        recent.append(moment)
        self._captures[uuid] = recent

    async def screenshot(
        self,
        uuid: str,
        *,
        max_size: tuple[int, int] | None = None,
        image_format: str = "png",
        quality: int = -1,
        region: Sequence[float] | None = None,
        region_grid: Geometry | None = None,
    ) -> Shot:
        """Capture the screen (or a zoomed region given in screenshot coordinates).

        ``region_grid``: the grid ``region`` was read in (the agent's last screenshot,
        which may have had another size); defaults to this capture's own grid.
        """

        fmt = "jpeg" if image_format.lower() in {"jpg", "jpeg"} else "png"
        try:
            info = await self.display_info(uuid, fresh=True)
        except (NativeUnavailableError, DisplayUnavailableError):
            if region is not None:
                raise ComputerError("Zooming needs the Parallels SDK display link, which is not available for this VM.")
            return await self._fallback_screenshot(uuid, max_size, fmt)
        limit_w, limit_h = max_size or self._max_size
        geometry = Geometry.fit(int(info["width"]), int(info["height"]), limit_w, limit_h)

        guest_region: tuple[int, int, int, int] | None = None
        if region is not None:
            if len(region) != 4:
                raise ComputerError("region must be [x, y, width, height] in screenshot coordinates")
            rx, ry, rw, rh = (float(v) for v in region)
            if rw <= 0 or rh <= 0:
                raise ComputerError("region width and height must be positive")
            grid = geometry
            if region_grid is not None and (region_grid.screen_width, region_grid.screen_height) == (
                geometry.screen_width,
                geometry.screen_height,
            ):
                grid = region_grid
            x0, y0 = grid.to_screen(rx, ry)
            x1, y1 = grid.edge_to_screen(rx + rw, ry + rh)
            guest_region = (x0, y0, max(1, x1 - x0), max(1, y1 - y0))
            limit_w, limit_h = max_size or self._max_size
            zoom_scale = min(1.0, limit_w / guest_region[2], limit_h / guest_region[3])
            out_size = (max(1, int(guest_region[2] * zoom_scale)), max(1, int(guest_region[3] * zoom_scale)))
            capture_region = list(guest_region)
        else:
            out_size = (geometry.shot_width, geometry.shot_height)
            capture_region = [0, 0, geometry.screen_width, geometry.screen_height]

        try:
            _, data = await self._native.call(
                "capture",
                uuid=uuid,
                format=fmt,
                quality=int(quality if quality is not None else -1),
                region=capture_region,
                scale_to=list(out_size),
                timeout=30,
            )
        except NativeUnavailableError:
            if region is not None:
                raise ComputerError("Zooming needs the Parallels SDK display link, which is not available for this VM.")
            return await self._fallback_screenshot(uuid, max_size, fmt)
        except NativeError as exc:
            if isinstance(_wrap(exc), DisplayUnavailableError) and region is None:
                return await self._fallback_screenshot(uuid, max_size, fmt)
            raise _wrap(exc) from exc
        return Shot(
            data=data,
            mime_type="image/jpeg" if fmt == "jpeg" else "image/png",
            geometry=geometry,
            region=guest_region,
            image_size=out_size,
            captured_at=time.time(),
        )

    async def _fallback_screenshot(self, uuid: str, max_size: tuple[int, int] | None, fmt: str = "png") -> Shot:
        """``prlctl capture`` + ``sips`` when the SDK cannot be loaded."""

        with tempfile.TemporaryDirectory(prefix="pmcp-") as tmp:
            path = Path(tmp) / "screen.png"
            result = await self._prlctl("capture", uuid, "--file", str(path), timeout=30.0)
            if not result.ok:
                raise PrlCommandError(result)
            width, height = _png_size(path.read_bytes())
            limit_w, limit_h = max_size or self._max_size
            geometry = Geometry.fit(width, height, limit_w, limit_h)
            if geometry.shot_width != width:
                await run_argv(
                    "sips", "-z", str(geometry.shot_height), str(geometry.shot_width), str(path), timeout=30.0
                )
            mime = "image/png"
            if fmt == "jpeg":
                jpeg = Path(tmp) / "screen.jpg"
                converted = await run_argv(
                    "sips", "-s", "format", "jpeg", "-s", "formatOptions", "82", str(path), "--out", str(jpeg), timeout=30.0
                )
                if converted.ok and jpeg.exists():
                    path, mime = jpeg, "image/jpeg"
            data = path.read_bytes()
        return Shot(data, mime, geometry, None, (geometry.shot_width, geometry.shot_height), time.time())

    async def steady_screenshot(self, uuid: str, *, attempts: int = 4, **kwargs: Any) -> Shot:
        """A screenshot that two captures in a row agree on.

        Seen on GNOME guests: the first capture after a window appears shows the screen
        without it (or partway through its open animation), even seconds later, and the
        next capture is right. Small captures do not prevent it. So capture until two
        consecutive frames match (a still screen costs one extra capture); a screen that
        never stops changing (video) gets the last frame after ``attempts`` captures.
        """

        previous = await self.screenshot(uuid, **kwargs)
        for _ in range(max(1, attempts) - 1):
            current = await self.screenshot(uuid, **kwargs)
            if current.data == previous.data:
                return current
            previous = current
        return previous

    async def fingerprint(self, uuid: str, size: tuple[int, int] = (192, 120)) -> str:
        """A cheap hash of a tiny capture, for change and settle detection."""

        geometry = await self.geometry(uuid, size)
        _, data = await self._native.call(
            "capture",
            uuid=uuid,
            format="png",
            quality=-1,
            region=[0, 0, geometry.screen_width, geometry.screen_height],
            scale_to=[geometry.shot_width, geometry.shot_height],
            timeout=20,
        )
        return hashlib.blake2b(data, digest_size=12).hexdigest()

    async def wait_until_settled(
        self,
        uuid: str,
        *,
        timeout_s: float = 2.5,
        interval_s: float = 0.12,
        min_wait_s: float = 0.35,
        stable_frames: int = 3,
    ) -> bool:
        """Return once the screen has stopped changing (or the timeout passes).

        Guests repaint asynchronously, and apps often take a few hundred ms to
        even start reacting (a Save dialog, a menu animation). So wait
        ``min_wait_s`` first, then require ``stable_frames`` identical tiny
        captures in a row. Measured on GNOME: a single "two equal frames" check
        returned a half-drawn frame while a dialog was opening.
        """

        await asyncio.sleep(max(0.0, min(min_wait_s, timeout_s)))
        deadline = time.monotonic() + max(0.0, timeout_s - min_wait_s)
        try:
            previous = await self.fingerprint(uuid)
        except (NativeError, ComputerError):
            return False
        same = 1
        while time.monotonic() < deadline:
            await asyncio.sleep(interval_s)
            try:
                current = await self.fingerprint(uuid)
            except (NativeError, ComputerError):
                return False
            if current == previous:
                same += 1
                if same >= stable_frames:
                    return True
            else:
                same = 1
                previous = current
        return False

    async def frame_stats(self, uuid: str) -> tuple[float, bool]:
        """Black fraction, and whether any pixel is bright, in a 160x120 BMP."""

        _, data = await self._native.call(
            "capture", uuid=uuid, format="bmp", quality=-1, region=[0, 0, 0, 0], scale_to=[160, 120], timeout=20
        )
        return bmp_frame_stats(data)

    async def black_fraction(self, uuid: str) -> float:
        """Share of near-black pixels in a 160x120 capture (uncompressed BMP, ~35 ms)."""

        fraction, _bright = await self.frame_stats(uuid)
        return fraction

    async def wait_for_complete_frame(self, uuid: str, *, timeout_s: float = 2.4, threshold: float = 0.12) -> float:
        """Wait out transient black regions before a screenshot is returned.

        On GNOME guests a window being mapped or unmapped (a Save dialog, a
        menu) can leave a large pure-black area in the framebuffer for up to a
        second after the screen otherwise looks still. Re-check until it fills in,
        or until it holds steady (then the content really is that dark).
        """

        try:
            black = await self.black_fraction(uuid)
        except (NativeError, ComputerError, ValueError):
            return 0.0
        if black <= threshold:
            return black
        deadline = time.monotonic() + max(0.0, timeout_s)
        steady = 0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.4)
            try:
                current = await self.black_fraction(uuid)
            except (NativeError, ComputerError, ValueError):
                return black
            if current <= threshold:
                return current
            steady = steady + 1 if abs(current - black) < 0.005 else 0
            black = current
            if steady >= 3:
                break
        return black

    async def wait_for_change(self, uuid: str, *, timeout_s: float = 10.0, interval_s: float = 0.25) -> bool:
        baseline = await self.fingerprint(uuid)
        deadline = time.monotonic() + max(0.0, timeout_s)
        while time.monotonic() < deadline:
            await asyncio.sleep(interval_s)
            if await self.fingerprint(uuid) != baseline:
                return True
        return False

    # -- mouse ----------------------------------------------------------------------

    def cursor(self, uuid: str) -> tuple[int, int] | None:
        return self._cursor.get(uuid)

    async def _mouse(self, uuid: str, events: list[dict[str, Any]]) -> None:
        mode = self._mouse_mode.get(uuid, "absolute")
        relative_end: tuple[int, int] | None = None
        sent = events
        if mode == "relative":
            sent, relative_end = self._to_relative(uuid, events)
        try:
            await self._native.call("mouse", uuid=uuid, events=sent, timeout=30)
        except BaseException as exc:
            # A batch meant to end with every button up (a click, a drag) must not
            # leave one held down in the guest because it failed partway through.
            if sent and not sent[-1].get("buttons") and any(e.get("buttons") for e in sent):
                await asyncio.shield(self._release_buttons(uuid, mode, events[-1]))
            if isinstance(exc, NativeUnavailableError):
                raise ComputerError(
                    "Mouse input needs the Parallels Virtualization SDK, which could not be loaded on this Mac "
                    f"({exc}). Keyboard and screenshots still work."
                ) from exc
            if isinstance(exc, NativeError):
                wrapped = _wrap(exc)
                if isinstance(wrapped, DisplayUnavailableError):
                    raise ComputerError(
                        f"Mouse input is not available for this VM through Parallels ({wrapped}). Use the keyboard "
                        "(vm_key: Tab/arrows/Return) or commands (vm_run) instead."
                    ) from exc
                raise wrapped from exc
            raise
        if relative_end is not None:
            self._cursor[uuid] = relative_end
        for event in sent:
            if "x" in event and event.get("mode", "absolute") == "absolute":
                self._cursor[uuid] = (int(event["x"]), int(event["y"]))

    async def _release_buttons(self, uuid: str, mode: str, last: dict[str, Any]) -> None:
        """Best effort: one "no buttons pressed" event where the failed batch was going."""

        if mode == "relative":
            event: dict[str, Any] = {"mode": "relative", "dx": 0, "dy": 0, "buttons": 0}
        else:
            event = {"x": int(last.get("x", 0)), "y": int(last.get("y", 0)), "buttons": 0}
        try:
            await self._native.call("mouse", uuid=uuid, events=[event], timeout=10)
        except Exception:
            pass
        self._held[uuid] = 0

    def _to_relative(self, uuid: str, events: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], tuple[int, int]]:
        converted = []
        cx, cy = self._cursor.get(uuid, (0, 0))
        for event in events:
            x, y = int(event.get("x", cx)), int(event.get("y", cy))
            converted.append(
                {
                    "mode": "relative",
                    "dx": x - cx,
                    "dy": y - cy,
                    "buttons": event.get("buttons", 0),
                    "scroll_y": event.get("scroll_y", 0),
                    "scroll_x": event.get("scroll_x", 0),
                    "delay_ms": event.get("delay_ms", 0),
                }
            )
            cx, cy = x, y
        # The caller commits (cx, cy) as the cursor only once the move succeeded.
        return converted, (cx, cy)

    def set_mouse_mode(self, uuid: str, mode: str) -> None:
        if mode not in {"absolute", "relative"}:
            raise ValueError("mouse mode must be 'absolute' or 'relative'")
        self._mouse_mode[uuid] = mode

    async def move(self, uuid: str, x: int, y: int) -> None:
        held = self._held.get(uuid, 0)
        await self._mouse(uuid, [{"x": x, "y": y, "buttons": held}])

    async def click(
        self,
        uuid: str,
        x: int,
        y: int,
        *,
        button: MouseButton = "left",
        count: int = 1,
        modifiers: Iterable[str] = (),
        hold_ms: int = 0,
    ) -> None:
        if count < 1 or count > 3:
            raise ComputerError("click count must be 1, 2 or 3")
        bit = _button_bit(button)
        mods = [key_code_for(m) for m in modifiers]
        # Modifiers are held across the click and released afterwards. A login
        # field (GDM's username box) still does not extend a selection on
        # shift-click; that is the field, not a dropped modifier.
        if mods:
            await self._keys(uuid, [KeyEvent(code, True) for code in mods], delay_ms=15)
        try:
            events: list[dict[str, Any]] = [{"x": x, "y": y, "buttons": 0, "delay_ms": 25}]
            for index in range(count):
                events.append({"x": x, "y": y, "buttons": bit, "delay_ms": max(30, hold_ms)})
                gap = CLICK_GAP_MS if index < count - 1 else 0
                events.append({"x": x, "y": y, "buttons": 0, "delay_ms": gap})
            await self._mouse(uuid, events)
        finally:
            if mods:
                await self._keys(uuid, [KeyEvent(code, False) for code in reversed(mods)], delay_ms=15)
        self._held[uuid] = 0

    async def button(self, uuid: str, *, button: MouseButton = "left", down: bool, x: int | None = None, y: int | None = None) -> None:
        bit = _button_bit(button)
        held = self._held.get(uuid, 0)
        held = held | bit if down else held & ~bit
        if x is not None and y is not None:
            cx, cy = x, y
        elif uuid in self._cursor:
            cx, cy = self._cursor[uuid]
        else:
            # Absolute events always carry a position: a guessed (0, 0) would move the
            # pointer into the hot corner (GNOME Activities) or a menu.
            raise ComputerError(
                "The pointer position is not known yet (no move or click in this session): pass x and y, "
                "where the pointer is, for the button press or release."
            )
        await self._mouse(uuid, [{"x": cx, "y": cy, "buttons": held, "delay_ms": 20}])
        self._held[uuid] = held

    async def drag(
        self,
        uuid: str,
        path: Sequence[tuple[int, int]],
        *,
        button: MouseButton = "left",
        duration_ms: int = 450,
        modifiers: Iterable[str] = (),
    ) -> None:
        if len(path) < 2:
            raise ComputerError("a drag needs at least a start and an end point")
        bit = _button_bit(button)
        points = _interpolate(path, steps_per_segment=max(4, min(40, duration_ms // 25)))
        step_delay = max(5, duration_ms // max(1, len(points)))
        mods = [key_code_for(m) for m in modifiers]
        if mods:
            await self._keys(uuid, [KeyEvent(code, True) for code in mods], delay_ms=15)
        try:
            start = points[0]
            events: list[dict[str, Any]] = [
                {"x": start[0], "y": start[1], "buttons": 0, "delay_ms": 40},
                {"x": start[0], "y": start[1], "buttons": bit, "delay_ms": 90},
            ]
            events += [{"x": px, "y": py, "buttons": bit, "delay_ms": step_delay} for px, py in points[1:]]
            end = points[-1]
            events += [
                {"x": end[0], "y": end[1], "buttons": bit, "delay_ms": 80},
                {"x": end[0], "y": end[1], "buttons": 0, "delay_ms": 20},
            ]
            await self._mouse(uuid, events)
        finally:
            if mods:
                await self._keys(uuid, [KeyEvent(code, False) for code in reversed(mods)], delay_ms=15)
        self._held[uuid] = 0

    async def scroll(
        self,
        uuid: str,
        x: int,
        y: int,
        *,
        direction: Literal["up", "down", "left", "right"] = "down",
        amount: int = 3,
        modifiers: Iterable[str] = (),
    ) -> None:
        """Scroll by ``amount`` wheel notches at (x, y), in the guest's own wheel units."""

        if amount < 1:
            raise ComputerError("scroll amount must be at least 1")
        amount = min(int(amount), 50)
        # PrlDevMouse_SetPosEx wheel axes follow the Windows convention: a positive
        # z notch scrolls up (wheel pushed away), a positive w notch scrolls right.
        # Verified on an Ubuntu guest: z=+1 moved a list towards its top.
        dy = -amount if direction == "down" else amount if direction == "up" else 0
        dx = amount if direction == "right" else -amount if direction == "left" else 0
        mods = [key_code_for(m) for m in modifiers]
        held = self._held.get(uuid, 0)
        if mods:
            await self._keys(uuid, [KeyEvent(code, True) for code in mods], delay_ms=15)
        try:
            events: list[dict[str, Any]] = [{"x": x, "y": y, "buttons": held, "delay_ms": 30}]
            step_y = 1 if dy > 0 else -1 if dy < 0 else 0
            step_x = 1 if dx > 0 else -1 if dx < 0 else 0
            for _ in range(max(abs(dy), abs(dx))):
                events.append({"x": x, "y": y, "buttons": held, "scroll_y": step_y, "scroll_x": step_x, "delay_ms": 35})
            await self._mouse(uuid, events)
        finally:
            if mods:
                await self._keys(uuid, [KeyEvent(code, False) for code in reversed(mods)], delay_ms=15)

    # -- keyboard -------------------------------------------------------------------

    async def _keys(self, uuid: str, events: Sequence[KeyEvent], *, delay_ms: int = KEY_DELAY_MS) -> int:
        sent = 0
        down: set[int] = set()  # keys this call has pressed and not yet released
        for start in range(0, len(events), CHUNK_EVENTS):
            chunk = events[start : start + CHUNK_EVENTS]
            payload = [[event.code, event.pressed, delay_ms] for event in chunk]
            try:
                try:
                    await self._native.call("keys", uuid=uuid, events=payload, timeout=30 + len(chunk) * delay_ms / 1000)
                except NativeUnavailableError:
                    await self._fallback_keys(uuid, chunk, delay_ms)
                except NativeError as exc:
                    wrapped = _wrap(exc)
                    if not isinstance(wrapped, DisplayUnavailableError):
                        raise wrapped from exc
                    await self._fallback_keys(uuid, chunk, delay_ms)
            except BaseException:
                # Never leave a modifier (or any key) held down in the guest. Include the
                # keys this chunk was releasing: a release-only call (the end of hold(), the
                # modifier-up after a ctrl-click) that fails or is cancelled must still try.
                stuck = down | {event.code for event in chunk}
                if stuck:
                    await asyncio.shield(self._release_keys(uuid, stuck))
                raise
            for event in chunk:
                (down.add if event.pressed else down.discard)(event.code)
            sent += len(chunk)
        return sent

    async def _release_keys(self, uuid: str, codes: Iterable[int]) -> None:
        """Best effort key-ups after a failed batch; releasing an unpressed key is harmless."""

        payload = [[code, False, 5] for code in sorted(codes)]
        try:
            await self._native.call("keys", uuid=uuid, events=payload, timeout=10)
        except NativeError as exc:
            if isinstance(exc, NativeUnavailableError) or isinstance(_wrap(exc), DisplayUnavailableError):
                try:
                    await self._fallback_keys(uuid, [KeyEvent(code, False) for code in sorted(codes)], 5)
                except Exception:
                    pass
        except Exception:
            pass

    async def _fallback_keys(self, uuid: str, events: Sequence[KeyEvent], delay_ms: int) -> None:
        """``prlctl send-key-event -j`` with a JSON array on stdin (one call per chunk)."""

        import json as _json

        payload = _json.dumps(
            [{"key": event.code, "event": "press" if event.pressed else "release", "delay": max(1, delay_ms)} for event in events]
        )
        result: CommandResult = await self._prlctl(
            "send-key-event", uuid, "-j", stdin=payload, timeout=30.0 + len(events) * max(1, delay_ms) / 1000
        )
        if not result.ok:
            raise PrlCommandError(result)

    async def press(self, uuid: str, chords: Sequence[str], *, repeat: int = 1, delay_ms: int = 40) -> int:
        """Press chords like ``"ctrl+c"`` or ``"Return"`` in order, ``repeat`` times."""

        events: list[KeyEvent] = []
        for _ in range(max(1, min(int(repeat), 100))):
            for chord in chords:
                events.extend(chord_events(chord))
        return await self._keys(uuid, events, delay_ms=delay_ms)

    async def hold(self, uuid: str, keys_: Sequence[str], duration_s: float) -> None:
        codes = [key_code_for(k) for k in keys_]
        await self._keys(uuid, [KeyEvent(c, True) for c in codes], delay_ms=15)
        try:
            await asyncio.sleep(min(max(duration_s, 0.0), 30.0))
        finally:
            await self._keys(uuid, [KeyEvent(c, False) for c in reversed(codes)], delay_ms=15)

    async def type_keys(self, uuid: str, text: str, *, delay_ms: int = KEY_DELAY_MS) -> int:
        bad = untypeable_chars(text)
        if bad:
            raise ComputerError(
                "These characters have no key on a US keyboard and cannot be typed as keystrokes: "
                + " ".join(repr(c) for c in bad)
                + ". Use method='paste' (needs Parallels Tools) instead."
            )
        return await self._keys(uuid, text_events(text), delay_ms=delay_ms)


def key_code_for(name: str) -> int:
    return KEY_CODES[normalize_key(name)]


def _button_bit(button: str) -> int:
    try:
        return BUTTON_BITS[button]
    except KeyError as exc:
        raise ComputerError(f"unknown mouse button {button!r}; use left, right, middle, back or forward") from exc


def _interpolate(path: Sequence[tuple[int, int]], *, steps_per_segment: int) -> list[tuple[int, int]]:
    points: list[tuple[int, int]] = [tuple(map(int, path[0]))]  # type: ignore[list-item]
    for (x0, y0), (x1, y1) in zip(path, path[1:]):
        distance = math.hypot(x1 - x0, y1 - y0)
        steps = max(1, min(steps_per_segment, int(distance // 6) or 1))
        for step in range(1, steps + 1):
            t = step / steps
            # ease in/out so the guest sees a hand-like drag, not a teleport
            eased = t * t * (3 - 2 * t)
            points.append((int(round(x0 + (x1 - x0) * eased)), int(round(y0 + (y1 - y0) * eased))))
    return points


def bmp_frame_stats(data: bytes) -> tuple[float, bool]:
    """Black fraction, and whether any channel is brighter than a text console.

    A Linux tty is mostly black with bright glyphs. That is not a sleeping display.
    """

    import struct

    if data[:2] != b"BM" or len(data) < 54:
        raise ValueError("not a BMP image")
    offset = struct.unpack_from("<I", data, 10)[0]
    width, height = struct.unpack_from("<ii", data, 18)
    bpp = struct.unpack_from("<H", data, 28)[0]
    if bpp not in (24, 32):
        raise ValueError(f"unsupported BMP depth {bpp}")
    step = bpp // 8
    width, height = abs(width), abs(height)
    stride = (width * step + 3) & ~3
    black = 0
    bright = False
    for row in range(height):
        start = offset + row * stride
        line = data[start : start + width * step]
        for index in range(0, len(line) - 2, step):
            blue, green, red = line[index], line[index + 1], line[index + 2]
            if blue < 4 and green < 4 and red < 4:
                black += 1
            if blue > 80 or green > 80 or red > 80:
                bright = True
    total = width * height
    return (black / total if total else 0.0), bright


def bmp_black_fraction(data: bytes) -> float:
    """Fraction of pixels with every channel below 4 in an uncompressed 24/32-bit BMP."""

    fraction, _bright = bmp_frame_stats(data)
    return fraction


def _png_size(data: bytes) -> tuple[int, int]:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ComputerError("Parallels returned a screenshot that is not a PNG")
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def _explain(exc: NativeError) -> str:
    name = exc.name or ""
    if name in {"PRL_ERR_IO_STOPPED", "PRL_ERR_DISP_VM_IS_NOT_STARTED", "PRL_ERR_DISP_VM_IS_NOT_RUNNING"}:
        return "The VM is not running (or is suspended/paused), so its screen and input are unavailable. Start or resume it first."
    if name == "PRL_ERR_IO_NO_CONNECTION":
        return "Lost the display connection to the VM. It may be restarting; try again in a few seconds."
    if name == "PRL_ERR_IO_UNKNOWN_VM_ID":
        return "Parallels no longer knows this VM. Re-run vm_list."
    return str(exc)
