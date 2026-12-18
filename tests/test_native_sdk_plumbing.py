"""Sdk session plumbing with stubbed ctypes entry points (no libprl_sdk)."""

from __future__ import annotations

import ctypes as C
import struct
import unittest

from parallels_mcp.native.sdk import Sdk, SdkError, SdkUnavailableError, image_size
from tests.test_native_sdk_pure import _png


def _jpeg(width: int, height: int) -> bytes:
    return b"\xff\xd8\xff\xc0\x00\x11\x08" + struct.pack(">HH", height, width) + b"\x03\x01\x11\x00\xff\xd9"


UUID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_CAPTURE_BUFFERS: list[object] = []

def _poke_uint32(ref, value: int) -> None:
    """Write through a ctypes byref() or POINTER argument."""
    from ctypes import POINTER, c_uint32, cast

    if hasattr(ref, "_obj"):
        ref._obj.value = int(value)
        return
    cast(ref, POINTER(c_uint32)).contents.value = int(value)


def _poke_void_p(ref, address: int) -> None:
    from ctypes import POINTER, c_void_p, cast

    if hasattr(ref, "_obj"):
        ref._obj.value = address
        return
    cast(ref, POINTER(c_void_p)).contents = c_void_p(address)


def _tools_info_state_writer(_info, state) -> int:
    _poke_uint32(state, 2)
    return 0


def _set_contents(value: object, *, extra_args: int = 0):
    def writer(*args):
        from ctypes import c_int, c_uint32, c_void_p

        ref = args[extra_args]
        try:
            ref.contents = value  # type: ignore[assignment]
            return 0
        except AttributeError:
            pass
        if isinstance(value, (c_int, c_uint32)):
            _poke_uint32(ref, int(value.value))
        elif isinstance(value, c_void_p):
            _poke_void_p(ref, int(value.value or 0))
        else:
            raise TypeError(type(value))
        return 0

    return writer


def _stub_sdk() -> Sdk:
    sdk = Sdk.__new__(Sdk)  # type: ignore[call-arg]
    sdk._server = C.c_void_p(1)
    sdk._vms = {}
    sdk._displays = set()
    sdk._init = lambda *_a: 0  # type: ignore[method-assign,assignment]
    sdk._srv_create = _set_contents(C.c_void_p(9))  # type: ignore[method-assign]
    sdk._login_local = lambda *_a: C.c_void_p(10)  # type: ignore[method-assign,assignment]
    sdk._free = lambda *_a: 0  # type: ignore[method-assign,assignment]
    sdk._buffer_free = lambda *_a: 0  # type: ignore[method-assign,assignment]
    sdk._job_wait = lambda *_a: 0  # type: ignore[method-assign,assignment]
    sdk._job_retcode = _set_contents(C.c_int(0))  # type: ignore[method-assign]
    sdk._job_result = _set_contents(C.c_void_p(11))  # type: ignore[method-assign]
    sdk._result_param = _set_contents(C.c_void_p(12))  # type: ignore[method-assign]
    sdk._get_vm_config = lambda *_a: C.c_void_p(13)  # type: ignore[method-assign,assignment]
    sdk._display_connect = lambda *_a: C.c_void_p(14)  # type: ignore[method-assign,assignment]
    sdk._display_disconnect = lambda *_a: 0  # type: ignore[method-assign,assignment]
    sdk._sliding_mouse = _set_contents(C.c_uint32(1), extra_args=1)  # type: ignore[method-assign]
    sdk._dynres = _set_contents(C.c_uint32(0), extra_args=1)  # type: ignore[method-assign]
    sdk._displays_count = _set_contents(C.c_uint32(1), extra_args=1)  # type: ignore[method-assign]
    sdk._tools_state = lambda _vm: C.c_void_p(15)  # type: ignore[method-assign,assignment]
    sdk._tools_info_state = _tools_info_state_writer  # type: ignore[method-assign]
    sdk._check = lambda _call, code: None  # type: ignore[method-assign,assignment]
    sdk._vm_name = _vm_name_stub(sdk)  # type: ignore[method-assign]
    sdk._capture_to_buffer = _capture_jpeg  # type: ignore[method-assign,assignment]
    return sdk


def _vm_name_stub(_sdk: Sdk):
    def vm_name(_vm, buf, size):
        from ctypes import POINTER, cast, c_uint32

        try:
            size_ref = size.contents if hasattr(size, "contents") else cast(size, POINTER(c_uint32)).contents
        except AttributeError:
            size_ref = cast(size, POINTER(c_uint32)).contents
        if not buf:
            size_ref.value = 6
            return 0
        C.memmove(buf, b"Ubuntu\x00", 7)
        return 0

    return vm_name


def _capture_jpeg(vm, data_ref, len_ref, *_rest: object) -> int:
    payload = _jpeg(800, 600)
    buf = C.create_string_buffer(payload)
    _CAPTURE_BUFFERS.append(buf)
    _poke_void_p(data_ref, C.addressof(buf))
    _poke_uint32(len_ref, len(payload))
    return 0


class SdkPlumbingTests(unittest.TestCase):
    def test_start_is_idempotent_and_vm_name_reads_guest_label(self) -> None:
        sdk = _stub_sdk()
        sdk.start()
        sdk.start()
        name = sdk.vm_name(UUID)
        self.assertEqual(name, "Ubuntu")

    def test_tools_state_without_probes_reports_unknown(self) -> None:
        sdk = _stub_sdk()
        sdk._tools_state = None  # type: ignore[assignment]
        sdk._tools_info_state = None  # type: ignore[assignment]
        self.assertEqual(sdk.tools_state(UUID), "unknown")

    def test_close_frees_server_and_display_handles(self) -> None:
        sdk = _stub_sdk()
        sdk._displays.add(UUID)
        sdk._vms[UUID] = C.c_void_p(3)
        freed: list[object] = []
        sdk._free_handle = lambda handle: freed.append(handle)  # type: ignore[method-assign]
        sdk._free = lambda handle: freed.append(handle)  # type: ignore[method-assign]
        sdk._logoff = lambda *_a: C.c_void_p(1)  # type: ignore[method-assign,assignment]
        sdk._deinit = lambda: 0  # type: ignore[method-assign,assignment]
        sdk._display_disconnect = lambda *_a: 0  # type: ignore[method-assign,assignment]
        sdk.close()
        self.assertIsNone(sdk._server)
        self.assertNotIn(UUID, sdk._vms)

    def test_wait_without_a_job_raises_sdk_error(self) -> None:
        sdk = _stub_sdk()
        with self.assertRaises(SdkError):
            sdk._wait("PrlSrv_LoginLocalEx", None, 1000)

    def test_capture_empty_buffer_is_an_sdk_error(self) -> None:
        sdk = _stub_sdk()
        sdk._capture_to_buffer = lambda *_a: 0  # type: ignore[method-assign,assignment]
        with self.assertRaises(SdkError):
            sdk.capture(UUID)

    def test_display_connect_is_idempotent(self) -> None:
        sdk = _stub_sdk()
        calls: list[str] = []
        sdk._wait = lambda call, job, _t: calls.append(call) or C.c_void_p(1)  # type: ignore[method-assign]
        sdk.display_connect(UUID)
        sdk.display_connect(UUID)
        self.assertEqual(calls.count("PrlDevDisplay_ConnectToVm"), 1)

    def test_missing_capture_api_is_unavailable(self) -> None:
        sdk = _stub_sdk()
        sdk._capture_to_buffer = None  # type: ignore[assignment]
        with self.assertRaises(SdkUnavailableError):
            sdk.capture(UUID)

    def test_tools_state_maps_sdk_codes(self) -> None:
        # The stub's PrlVmToolsInfo_GetState writes 2, which the SDK documents as installed.
        sdk = _stub_sdk()
        self.assertEqual(sdk.tools_state(UUID), "installed")

    def test_screen_size_and_display_info_read_the_capture_header(self) -> None:
        # screen_size must not invent dimensions: it captures JPEG and parses the SOF header.
        # display_info adds the sliding-mouse / dynres / display-count flags on top.
        sdk = _stub_sdk()
        self.assertEqual(sdk.screen_size(UUID), {"width": 800, "height": 600})
        info = sdk.display_info(UUID)
        self.assertEqual(info["width"], 800)
        self.assertEqual(info["height"], 600)
        self.assertTrue(info["sliding_mouse"])
        self.assertFalse(info["dynamic_resolution"])
        self.assertEqual(info["displays"], 1)


def _capture_png(vm, data_ref, len_ref, *_rest: object) -> int:
    payload = _png(640, 480)
    buf = C.create_string_buffer(payload)
    _CAPTURE_BUFFERS.append(buf)
    _poke_void_p(data_ref, C.addressof(buf))
    _poke_uint32(len_ref, len(payload))
    return 0
