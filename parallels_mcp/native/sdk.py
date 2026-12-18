"""ctypes bindings for the Parallels Virtualization SDK that ships inside Parallels Desktop.

Only the remote-desktop slice of the C API is bound: display capture, absolute and
relative mouse input, keyboard input, and the status probes that decide which of
those a guest can accept. ``prlctl`` has no mouse command at all, so this is the
only host-side way to click inside a VM without macOS Accessibility permissions or
touching the user's real cursor.

Signatures follow the public *Parallels C API Reference* (Parallels Virtualization
SDK), verified against the ``libprl_sdk`` that Parallels Desktop 27 bundles. Every
call here blocks and the SDK is not re-entrant, so a single thread must own an
:class:`Sdk` instance. In this package that thread lives in a separate worker
process (see :mod:`parallels_mcp.native.worker`) so a native crash can never take
the MCP server down with it.
"""

from __future__ import annotations

import ctypes as C
import os
from pathlib import Path
import shutil
from typing import Any


# The API version prlctl 27 passes to PrlApi_InitEx (read from its call site). The
# bundled framework is "Versions/11", and the SDK refuses older-style versions.
API_VERSION = 0x000B0000
PAM_DESKTOP_MAC = 1
PSL_NORMAL_SECURITY = 1

# PRL_DISPLAY_CODEC_TYPE: PDCQ_HIGH_QUALITY | PDCC_NO_COMPRESSION
PDCT_HIGH_QUALITY_WITHOUT_COMPRESSION = (1 << 0) | (1 << 18)

# PRL_IMAGE_FORMAT
PIF_BMP = 0x50000009
PIF_JPG = 0x5000000A
PIF_PNG = 0x5000000B
IMAGE_FORMATS = {"png": PIF_PNG, "jpeg": PIF_JPG, "jpg": PIF_JPG, "bmp": PIF_BMP}

# PRL_KEY_EVENT
PKE_PRESS = 0x00
PKE_RELEASE = 0x80

# PRL_MOUSE_BUTTON (bit flags; the current button state is sent with every event)
PMB_NOBUTTON = 0
PMB_LEFT_BUTTON = 1 << 0
PMB_RIGHT_BUTTON = 1 << 1
PMB_MIDDLE_BUTTON = 1 << 2
PMB_XBUTTON1 = 1 << 3
PMB_XBUTTON2 = 1 << 4
MOUSE_BUTTONS = {
    "left": PMB_LEFT_BUTTON,
    "right": PMB_RIGHT_BUTTON,
    "middle": PMB_MIDDLE_BUTTON,
    "back": PMB_XBUTTON1,
    "forward": PMB_XBUTTON2,
}

# PRL_VM_TOOLS_STATE
TOOLS_STATES = {0: "unknown", 1: "not_installed", 2: "installed", 3: "outdated"}

# PRL_RESULT values are negative error numbers. Only the ones this package can hit
# are named; anything else is reported by number.
ERROR_NAMES = {
    1: "PRL_ERR_UNEXPECTED",
    3: "PRL_ERR_INVALID_ARG",
    4: "PRL_ERR_INVALID_HANDLE",
    5: "PRL_ERR_ACCESS_DENIED",
    6: "PRL_ERR_BUFFER_OVERRUN",
    7: "PRL_ERR_UNINITIALIZED",
    8: "PRL_ERR_UNIMPLEMENTED",
    9: "PRL_ERR_FAILURE",
    11: "PRL_ERR_DOUBLE_INIT",
    12: "PRL_ERR_SYMBOL_NOT_FOUND",
    14: "PRL_ERR_NO_DATA",
    15: "PRL_ERR_TIMEOUT",
    16: "PRL_ERR_OPERATION_FAILED",
    201: "PRL_ERR_VM_REQUEST_NOT_SUPPORTED",
    300: "PRL_ERR_IO_SEND_QUEUE_IS_FULL",
    301: "PRL_ERR_IO_STOPPED",
    302: "PRL_ERR_IO_UNKNOWN_VM_ID",
    303: "PRL_ERR_IO_CONNECTION_TIMEOUT",
    304: "PRL_ERR_IO_AUTHENTICATION_FAILED",
    370: "PRL_ERR_TOOLS_UNSUPPORTED_GUEST",
    377: "PRL_ERR_DISP_VM_IS_NOT_STARTED",
    401: "PRL_ERR_IO_NO_CONNECTION",
    404: "PRL_ERR_DISP_SHUTDOWN_IN_PROCESS",
    595: "PRL_ERR_DISP_VM_IS_NOT_RUNNING",
}

# Error numbers that mean "the display link is gone, reconnect and try again".
RECONNECTABLE = {4, 301, 302, 303, 401}

H = C.c_void_p


class SdkError(RuntimeError):
    """A Parallels SDK call returned a failure code."""

    def __init__(self, call: str, result: int) -> None:
        self.call = call
        self.result = result
        self.number = -result if result < 0 else result
        self.name = ERROR_NAMES.get(self.number, f"PRL_RESULT {result}")
        super().__init__(f"{call} failed: {self.name}")

    @property
    def reconnectable(self) -> bool:
        return self.number in RECONNECTABLE


class SdkUnavailableError(RuntimeError):
    """The Parallels Virtualization SDK library could not be found or loaded."""


class DisplayScreenSize(C.Structure):
    _pack_ = 1
    _fields_ = [
        ("width", C.c_uint32),
        ("height", C.c_uint32),
        ("depth", C.c_uint32),
        ("lineBytes", C.c_int32),
        ("display", C.c_uint32),
        ("displayX", C.c_int32),
        ("displayY", C.c_int32),
    ]


class MouseEventEx4(C.Structure):
    _pack_ = 1
    _fields_ = [
        ("x", C.c_int32),
        ("y", C.c_int32),
        ("z", C.c_int32),
        ("buttons", C.c_uint32),
        ("w", C.c_int32),
        ("z120", C.c_int32),
        ("w120", C.c_int32),
        ("pressure", C.c_uint32),
        ("x_tilt", C.c_int32),
        ("y_tilt", C.c_int32),
        ("twist", C.c_uint32),
    ]


_FRAMEWORK = Path("ParallelsVirtualizationSDK.framework") / "ParallelsVirtualizationSDK"


def find_sdk_library() -> Path | None:
    """Locate the SDK, preferring the copy that matches the installed ``prlctl``."""

    override = os.environ.get("PARALLELS_SDK_PATH")
    if override:
        path = Path(override).expanduser()
        return path if path.exists() else None

    candidates: list[Path] = []
    prlctl = shutil.which("prlctl")
    if prlctl:
        # /usr/local/bin/prlctl -> <app>/Contents/MacOS/prlctl
        contents = Path(os.path.realpath(prlctl)).parent.parent
        candidates.append(contents / "Frameworks" / _FRAMEWORK)
    candidates += [
        Path("/Applications/Parallels Desktop.app/Contents/Frameworks") / _FRAMEWORK,
        Path("/Library/Frameworks") / _FRAMEWORK,
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _u32(value: int) -> int:
    return value & 0xFFFFFFFF


def image_size(data: bytes) -> tuple[int, int]:
    """Width and height from a PNG or JPEG header."""

    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:2] == b"\xff\xd8":
        index = 2
        while index + 9 < len(data):
            if data[index] != 0xFF:
                index += 1
                continue
            marker = data[index + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                index += 2
                continue
            length = int.from_bytes(data[index + 2 : index + 4], "big")
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                height = int.from_bytes(data[index + 5 : index + 7], "big")
                width = int.from_bytes(data[index + 7 : index + 9], "big")
                return width, height
            index += 2 + length
    raise ValueError("not a PNG or JPEG image")


class Sdk:
    """One logged-in SDK session against the local Parallels Service."""

    def __init__(self, library: str | Path | None = None) -> None:
        path = Path(library) if library else find_sdk_library()
        if path is None:
            raise SdkUnavailableError(
                "Parallels Virtualization SDK not found. Install Parallels Desktop Pro "
                "or set PARALLELS_SDK_PATH to the ParallelsVirtualizationSDK binary."
            )
        try:
            self._lib = C.CDLL(str(path))
        except OSError as exc:
            raise SdkUnavailableError(f"Could not load the Parallels SDK at {path}: {exc}") from exc
        self.library_path = str(path)
        self._declare()
        self._server: Any = None
        self._vms: dict[str, Any] = {}
        self._displays: set[str] = set()

    # -- prototypes -----------------------------------------------------------------

    def _fn(self, name: str, restype: Any, *argtypes: Any) -> Any:
        try:
            func = getattr(self._lib, name)
        except AttributeError:
            return None
        func.restype = restype
        func.argtypes = list(argtypes)
        return func

    def _declare(self) -> None:
        P = C.POINTER
        f = self._fn
        self._init = f("PrlApi_InitEx", C.c_int, C.c_uint32, C.c_uint32, C.c_uint32, C.c_uint32)
        self._deinit = f("PrlApi_Deinit", C.c_int)
        self._console_logging = f("PrlApi_SwitchConsoleLogging", C.c_int, C.c_uint32)
        self._srv_create = f("PrlSrv_Create", C.c_int, P(H))
        self._login_local = f("PrlSrv_LoginLocalEx", H, H, C.c_char_p, C.c_uint32, C.c_uint32, C.c_uint32)
        self._logoff = f("PrlSrv_Logoff", H, H)
        self._get_vm_config = f("PrlSrv_GetVmConfig", H, H, C.c_char_p, C.c_uint32)
        self._job_wait = f("PrlJob_Wait", C.c_int, H, C.c_uint32)
        self._job_retcode = f("PrlJob_GetRetCode", C.c_int, H, P(C.c_int))
        self._job_result = f("PrlJob_GetResult", C.c_int, H, P(H))
        self._result_param = f("PrlResult_GetParam", C.c_int, H, P(H))
        self._free = f("PrlHandle_Free", C.c_int, H)
        self._buffer_free = f("PrlBuffer_Free", C.c_int, C.c_void_p)
        self._vm_name = f("PrlVmCfg_GetName", C.c_int, H, C.c_char_p, P(C.c_uint32))
        self._tools_state = f("PrlVm_GetToolsState", H, H)
        self._tools_info_state = f("PrlVmToolsInfo_GetState", C.c_int, H, P(C.c_uint32))
        self._display_connect = f("PrlDevDisplay_ConnectToVm", H, H, C.c_uint32)
        self._display_disconnect = f("PrlDevDisplay_DisconnectFromVm", C.c_int, H)
        self._displays_count = f("PrlDevDisplay_GetAvailableDisplaysCount", C.c_int, H, P(C.c_uint32))
        self._sliding_mouse = f("PrlDevDisplay_IsSlidingMouseEnabled", C.c_int, H, P(C.c_uint32))
        self._dynres = f("PrlDevDisplay_GetDynResToolStatus", C.c_int, H, P(C.c_uint32))
        self._set_configuration = f("PrlDevDisplay_SetConfiguration", C.c_int, H, P(DisplayScreenSize), C.c_int32)
        self._capture_to_buffer = f(
            "PrlDevDisplay_SyncCaptureScaledScreenRegionToBuffer",
            C.c_int,
            H,
            P(C.c_void_p),
            P(C.c_uint32),
            C.c_uint32,
            C.c_int32,
            C.c_uint32,
            C.c_uint32,
            C.c_uint32,
            C.c_uint32,
            C.c_uint32,
            C.c_uint32,
        )
        self._key_event = f("PrlDevKeyboard_SendKeyEventEx", C.c_int, H, C.c_uint32, C.c_uint32)
        self._mouse_set_pos_ex = f(
            "PrlDevMouse_SetPosEx", C.c_int, H, C.c_int32, C.c_int32, C.c_int32, C.c_int32, C.c_uint32
        )
        self._mouse_move_ex = f(
            "PrlDevMouse_MoveEx", C.c_int, H, C.c_int32, C.c_int32, C.c_int32, C.c_int32, C.c_uint32
        )
        self._mouse_event = f("PrlDevMouse_Event", C.c_int, H, P(MouseEventEx4), C.c_uint32, C.c_uint32)
        missing = [
            name
            for name, func in (
                ("PrlApi_InitEx", self._init),
                ("PrlSrv_LoginLocalEx", self._login_local),
                ("PrlDevDisplay_ConnectToVm", self._display_connect),
                ("PrlDevKeyboard_SendKeyEventEx", self._key_event),
                ("PrlDevMouse_SetPosEx", self._mouse_set_pos_ex),
            )
            if func is None
        ]
        if missing:
            raise SdkUnavailableError("Parallels SDK is missing required symbols: " + ", ".join(missing))

    # -- plumbing -------------------------------------------------------------------

    def _check(self, call: str, result: int) -> None:
        if result < 0:
            raise SdkError(call, result)

    def _wait(self, call: str, job: Any, timeout_ms: int) -> Any:
        """Wait for an async job; return its result handle (caller frees it)."""

        if not job:
            raise SdkError(call, -2)
        try:
            waited = self._job_wait(job, timeout_ms)
            if waited < 0:
                raise SdkError(call, waited)
            code = C.c_int(0)
            self._check(call, self._job_retcode(job, C.byref(code)))
            if code.value < 0:
                raise SdkError(call, code.value)
            result = H()
            if self._job_result(job, C.byref(result)) < 0:
                return None
            return result
        finally:
            self._free(job)

    def _free_handle(self, handle: Any) -> None:
        if handle:
            self._free(handle)

    # -- session --------------------------------------------------------------------

    def start(self) -> None:
        if self._server is not None:
            return
        if self._console_logging is not None:
            self._console_logging(0)
        result = self._init(API_VERSION, PAM_DESKTOP_MAC, 0, 0)
        if result < 0 and -result != 11:  # PRL_ERR_DOUBLE_INIT is fine
            raise SdkError("PrlApi_InitEx", result)
        server = H()
        self._check("PrlSrv_Create", self._srv_create(C.byref(server)))
        job = self._login_local(server, None, 0, PSL_NORMAL_SECURITY, 0)
        try:
            self._free_handle(self._wait("PrlSrv_LoginLocalEx", job, 30_000))
        except Exception:
            self._free(server)
            raise
        self._server = server

    def close(self) -> None:
        for uuid in list(self._displays):
            self.display_disconnect(uuid)
        for handle in self._vms.values():
            self._free_handle(handle)
        self._vms.clear()
        if self._server is not None:
            try:
                self._free_handle(self._wait("PrlSrv_Logoff", self._logoff(self._server), 10_000))
            except SdkError:
                pass
            self._free(self._server)
            self._server = None
        self._deinit()

    def _vm(self, uuid: str) -> Any:
        key = uuid.strip("{}").lower()
        handle = self._vms.get(key)
        if handle:
            return handle
        self.start()
        result = self._wait(
            "PrlSrv_GetVmConfig",
            self._get_vm_config(self._server, ("{" + key + "}").encode(), 0),
            15_000,
        )
        try:
            vm = H()
            self._check("PrlResult_GetParam", self._result_param(result, C.byref(vm)))
        finally:
            self._free_handle(result)
        self._vms[key] = vm
        return vm

    def forget(self, uuid: str) -> None:
        """Drop cached handles for a VM so the next call starts fresh."""

        key = uuid.strip("{}").lower()
        if key in self._displays:
            self.display_disconnect(key)
        handle = self._vms.pop(key, None)
        self._free_handle(handle)

    # -- queries --------------------------------------------------------------------

    def vm_name(self, uuid: str) -> str:
        vm = self._vm(uuid)
        size = C.c_uint32(0)
        self._vm_name(vm, None, C.byref(size))
        buffer = C.create_string_buffer(size.value + 1)
        size = C.c_uint32(size.value + 1)
        self._check("PrlVmCfg_GetName", self._vm_name(vm, buffer, C.byref(size)))
        return buffer.value.decode("utf-8", errors="replace")

    def tools_state(self, uuid: str) -> str:
        if self._tools_state is None or self._tools_info_state is None:
            return "unknown"
        vm = self._vm(uuid)
        result = self._wait("PrlVm_GetToolsState", self._tools_state(vm), 15_000)
        info = H()
        try:
            self._check("PrlResult_GetParam", self._result_param(result, C.byref(info)))
            state = C.c_uint32(0)
            self._check("PrlVmToolsInfo_GetState", self._tools_info_state(info, C.byref(state)))
            return TOOLS_STATES.get(state.value, f"state_{state.value}")
        finally:
            self._free_handle(info)
            self._free_handle(result)

    # -- display --------------------------------------------------------------------

    def display_connect(self, uuid: str) -> None:
        key = uuid.strip("{}").lower()
        if key in self._displays:
            return
        vm = self._vm(key)
        result = self._wait(
            "PrlDevDisplay_ConnectToVm",
            self._display_connect(vm, PDCT_HIGH_QUALITY_WITHOUT_COMPRESSION),
            20_000,
        )
        self._free_handle(result)
        self._displays.add(key)

    def display_disconnect(self, uuid: str) -> None:
        key = uuid.strip("{}").lower()
        self._displays.discard(key)
        vm = self._vms.get(key)
        if vm:
            self._display_disconnect(vm)

    def _display(self, uuid: str) -> Any:
        self.display_connect(uuid)
        return self._vm(uuid)

    def screen_size(self, uuid: str) -> dict[str, int]:
        """Primary display size in guest pixels.

        PrlDevDisplay_GetScreenSize segfaults in the SDK bundled with Parallels
        Desktop 27 for a plain (codec) display connection, and prlctl itself never
        calls it. A full-frame capture at JPEG quality 1 costs ~40 ms and its
        header carries the size, so read it from there instead.
        """

        data = self.capture(uuid, image_format="jpeg", quality=1)
        width, height = image_size(data)
        return {"width": width, "height": height}

    def display_info(self, uuid: str) -> dict[str, Any]:
        vm = self._display(uuid)
        info: dict[str, Any] = dict(self.screen_size(uuid))
        flag = C.c_uint32(0)
        if self._sliding_mouse is not None and self._sliding_mouse(vm, C.byref(flag)) >= 0:
            info["sliding_mouse"] = bool(flag.value)
        flag = C.c_uint32(0)
        if self._dynres is not None and self._dynres(vm, C.byref(flag)) >= 0:
            info["dynamic_resolution"] = bool(flag.value)
        count = C.c_uint32(0)
        if self._displays_count is not None and self._displays_count(vm, C.byref(count)) >= 0:
            info["displays"] = int(count.value)
        return info

    def capture(
        self,
        uuid: str,
        *,
        image_format: str = "png",
        quality: int = -1,
        region: tuple[int, int, int, int] | None = None,
        scale_to: tuple[int, int] | None = None,
    ) -> bytes:
        """Capture (part of) the primary display, optionally scaled, as encoded image bytes."""

        if self._capture_to_buffer is None:
            raise SdkUnavailableError("This Parallels SDK cannot capture to memory")
        vm = self._display(uuid)
        # A zero-sized region means "the whole screen", and a zero scale means
        # "native size"; this is how prlctl capture calls the SDK.
        x, y, width, height = (int(v) for v in (region or (0, 0, 0, 0)))
        if width < 0 or height < 0:
            raise ValueError("capture region must not have a negative size")
        scale_width, scale_height = scale_to or (0, 0)
        data = C.c_void_p()
        length = C.c_uint32(0)
        fmt = IMAGE_FORMATS.get(image_format.lower())
        if fmt is None:
            raise ValueError(f"unsupported image format {image_format!r}")
        self._check(
            "PrlDevDisplay_SyncCaptureScaledScreenRegionToBuffer",
            self._capture_to_buffer(
                vm,
                C.byref(data),
                C.byref(length),
                fmt,
                int(quality),
                x,
                y,
                width,
                height,
                int(scale_width),
                int(scale_height),
            ),
        )
        try:
            if not data.value or length.value == 0:
                raise SdkError("PrlDevDisplay_SyncCaptureScaledScreenRegionToBuffer", -14)
            return C.string_at(data.value, length.value)
        finally:
            if data.value and self._buffer_free is not None:
                self._buffer_free(data)

    def set_resolution(self, uuid: str, width: int, height: int) -> None:
        if self._set_configuration is None:
            raise SdkUnavailableError("This Parallels SDK cannot change guest resolution")
        vm = self._display(uuid)
        config = DisplayScreenSize(width=int(width), height=int(height), depth=32, lineBytes=0, display=0)
        self._check("PrlDevDisplay_SetConfiguration", self._set_configuration(vm, C.byref(config), 1))

    # -- input ----------------------------------------------------------------------

    def key(self, uuid: str, code: int, pressed: bool) -> None:
        vm = self._display(uuid)
        self._check(
            "PrlDevKeyboard_SendKeyEventEx",
            self._key_event(vm, int(code), PKE_PRESS if pressed else PKE_RELEASE),
        )

    def mouse_absolute(self, uuid: str, x: int, y: int, buttons: int = 0, scroll_y: int = 0, scroll_x: int = 0) -> None:
        vm = self._display(uuid)
        self._check(
            "PrlDevMouse_SetPosEx",
            self._mouse_set_pos_ex(vm, int(x), int(y), int(scroll_y), int(scroll_x), _u32(int(buttons))),
        )

    def mouse_relative(self, uuid: str, dx: int, dy: int, buttons: int = 0, scroll_y: int = 0, scroll_x: int = 0) -> None:
        vm = self._display(uuid)
        self._check(
            "PrlDevMouse_MoveEx",
            self._mouse_move_ex(vm, int(dx), int(dy), int(scroll_y), int(scroll_x), _u32(int(buttons))),
        )

    def mouse_event(
        self,
        uuid: str,
        x: int,
        y: int,
        buttons: int = 0,
        *,
        absolute: bool = True,
        scroll_y_120: int = 0,
        scroll_x_120: int = 0,
    ) -> None:
        """Send one PRL_IO_MOUSE_EVENT_EX4, which carries high-resolution wheel deltas."""

        if self._mouse_event is None:
            self.mouse_absolute(uuid, x, y, buttons, -(scroll_y_120 // 120), scroll_x_120 // 120)
            return
        vm = self._display(uuid)
        event = MouseEventEx4(
            x=int(x),
            y=int(y),
            z=0,
            buttons=_u32(int(buttons)),
            w=0,
            z120=int(scroll_y_120),
            w120=int(scroll_x_120),
        )
        self._check(
            "PrlDevMouse_Event",
            self._mouse_event(vm, C.byref(event), C.sizeof(MouseEventEx4), 1 if absolute else 0),
        )
