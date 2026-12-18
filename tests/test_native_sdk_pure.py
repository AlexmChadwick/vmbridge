"""Pure helpers in the Parallels SDK bindings (no loaded library required)."""

from __future__ import annotations

import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from parallels_mcp.native.sdk import (
    ERROR_NAMES,
    Sdk,
    SdkError,
    SdkUnavailableError,
    find_sdk_library,
    image_size,
)


def _png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IEND", b"")


class ImageSizeTests(unittest.TestCase):
    def test_png_and_jpeg_headers_yield_width_and_height(self) -> None:
        self.assertEqual(image_size(_png(640, 480)), (640, 480))
        # minimal JPEG SOF0 segment
        jpeg = b"\xff\xd8\xff\xc0\x00\x11\x08\x00\x2a\x01\x00\x03\x01\x11\x00"
        self.assertEqual(image_size(jpeg), (256, 42))

    def test_unknown_magic_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            image_size(b"not an image")


class FindSdkLibraryTests(unittest.TestCase):
    def test_override_honors_parallels_sdk_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "lib"
            marker.write_text("fake", encoding="utf-8")
            with mock.patch.dict("os.environ", {"PARALLELS_SDK_PATH": str(marker)}):
                self.assertEqual(find_sdk_library(), marker)

    def test_a_missing_override_returns_none(self) -> None:
        with mock.patch.dict("os.environ", {"PARALLELS_SDK_PATH": "/no/such/sdk"}, clear=False):
            self.assertIsNone(find_sdk_library())


class SdkErrorTests(unittest.TestCase):
    def test_reconnectable_codes_are_recognized(self) -> None:
        err = SdkError("PrlDevDisplay_ConnectToVm", -401)
        self.assertTrue(err.reconnectable)
        self.assertEqual(err.name, ERROR_NAMES[401])

    def test_sdk_constructor_reports_missing_files(self) -> None:
        with self.assertRaises(SdkUnavailableError):
            Sdk("/does/not/exist")

    def test_capture_rejects_unknown_formats_and_negative_regions(self) -> None:
        sdk = Sdk.__new__(Sdk)  # type: ignore[call-arg]
        sdk._capture_to_buffer = object()
        sdk._display = lambda _uuid: None  # type: ignore[method-assign,assignment]
        with self.assertRaises(ValueError):
            sdk.capture("uuid", image_format="tiff")
        with self.assertRaises(ValueError):
            sdk.capture("uuid", region=(0, 0, -10, 5))

    def test_capture_without_buffer_support_is_unavailable(self) -> None:
        sdk = Sdk.__new__(Sdk)  # type: ignore[call-arg]
        sdk._capture_to_buffer = None
        sdk._display = lambda _uuid: None  # type: ignore[method-assign,assignment]
        with self.assertRaises(SdkUnavailableError):
            sdk.capture("uuid")
