"""Sdk input helpers without loading libprl_sdk."""

from __future__ import annotations

import unittest
from unittest import mock

from parallels_mcp.native.sdk import MouseEventEx4, Sdk, SdkError, SdkUnavailableError, _u32


class SdkInputMethodTests(unittest.TestCase):
    def _blank(self) -> Sdk:
        sdk = Sdk.__new__(Sdk)  # type: ignore[call-arg]
        sdk._displays = set()
        sdk._vms = {"aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa": object()}
        sdk._display = mock.Mock(return_value=object())  # type: ignore[method-assign]
        sdk._check = mock.Mock(side_effect=lambda call, code: (_ for _ in ()).throw(SdkError(call, code)) if code < 0 else None)  # type: ignore[method-assign]
        sdk._key_event = mock.Mock(return_value=0)
        sdk._mouse_set_pos_ex = mock.Mock(return_value=0)
        sdk._mouse_move_ex = mock.Mock(return_value=0)
        sdk._mouse_event = mock.Mock(return_value=0)
        sdk._set_configuration = mock.Mock(return_value=0)
        return sdk

    def test_key_and_mouse_absolute_call_the_sdk(self) -> None:
        sdk = self._blank()
        sdk.key("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", 38, True)
        sdk.mouse_absolute("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", 1, 2, 1, 0, 0)
        sdk._key_event.assert_called_once()
        sdk._mouse_set_pos_ex.assert_called_once()

    def test_relative_and_event_paths_are_distinct(self) -> None:
        sdk = self._blank()
        sdk.mouse_relative("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", 3, 4, 0)
        sdk._mouse_move_ex.assert_called_once()
        sdk.mouse_event("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", 5, 6, 1, scroll_y_120=120)
        sdk._mouse_event.assert_called_once()
        sdk._mouse_event.reset_mock()
        sdk._mouse_event = None  # type: ignore[assignment]
        sdk.mouse_event("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", 5, 6, 1, scroll_y_120=240)
        sdk._mouse_set_pos_ex.assert_called()

    def test_set_resolution_requires_configuration_support(self) -> None:
        sdk = self._blank()
        sdk.set_resolution("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", 800, 600)
        sdk._set_configuration.assert_called_once()
        sdk._set_configuration = None  # type: ignore[assignment]
        with self.assertRaises(SdkUnavailableError):
            sdk.set_resolution("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", 800, 600)

    def test_forget_drops_cached_handles(self) -> None:
        sdk = self._blank()
        sdk._displays.add("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
        sdk.display_disconnect = mock.Mock()  # type: ignore[method-assign]
        sdk._free_handle = mock.Mock()  # type: ignore[method-assign]
        sdk.forget("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
        sdk.display_disconnect.assert_called_once()
        self.assertNotIn("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", sdk._vms)

    def test_button_masks_are_unsigned(self) -> None:
        self.assertEqual(_u32(-1), 0xFFFFFFFF)
