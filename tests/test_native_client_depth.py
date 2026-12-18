"""NativeClient protocol behavior with a scripted worker process."""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest import mock

from parallels_mcp.native.client import NativeClient, NativeError, NativeUnavailableError


class _Stream:
    def __init__(self, lines: list[bytes], blobs: list[bytes] | None = None) -> None:
        self._lines = list(lines)
        self._blobs = list(blobs or [])

    async def readline(self) -> bytes:
        if not self._lines:
            return b""
        return self._lines.pop(0)

    async def readexactly(self, n: int) -> bytes:
        if not self._blobs:
            raise asyncio.IncompleteReadError(partial=b"", expected=n)
        blob = self._blobs.pop(0)
        if len(blob) != n:
            raise asyncio.IncompleteReadError(partial=blob, expected=n)
        return blob

    def write(self, data: bytes) -> None:
        self.written = data

    async def drain(self) -> None:
        return None


class NativeClientProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_successful_call_returns_result_and_blob(self) -> None:
        client = NativeClient()
        header = json.dumps({"id": 1, "ok": True, "result": {"width": 10}, "blob": 3}).encode() + b"\n"
        stdout = _Stream([header], [b"PNG"])
        process = mock.Mock(returncode=None, stdin=stdout, stdout=stdout)
        with mock.patch.object(client, "_spawn", mock.AsyncMock(return_value=process)):
            result, blob = await client.call("display_info", uuid="u")
        self.assertEqual(result, {"width": 10})
        self.assertEqual(blob, b"PNG")

    async def test_a_worker_crash_is_reported_and_the_process_is_killed(self) -> None:
        client = NativeClient()
        stdout = _Stream([b""])
        process = mock.Mock(returncode=None, stdin=_Stream([]), stdout=stdout)
        kill = mock.AsyncMock()
        with mock.patch.object(client, "_spawn", mock.AsyncMock(return_value=process)), mock.patch.object(
            client, "_kill", kill
        ):
            with self.assertRaises(NativeError) as caught:
                await client.call("capture", uuid="u")
        self.assertEqual(caught.exception.kind, "crash")
        kill.assert_awaited()

    async def test_unavailable_errors_stick_and_block_later_calls(self) -> None:
        client = NativeClient()
        header = json.dumps(
            {"id": 1, "ok": False, "error": {"type": "unavailable", "message": "SDK missing"}}
        ).encode() + b"\n"
        stdout = _Stream([header])
        process = mock.Mock(returncode=None, stdin=stdout, stdout=stdout)
        with mock.patch.object(client, "_spawn", mock.AsyncMock(return_value=process)):
            with self.assertRaises(NativeUnavailableError):
                await client.call("display_info", uuid="u")
            with self.assertRaises(NativeUnavailableError):
                await client.call("display_info", uuid="u")
        self.assertIn("SDK", client.unavailable_reason or "")

    async def test_out_of_order_responses_trigger_a_restart_error(self) -> None:
        client = NativeClient()
        header = json.dumps({"id": 99, "ok": True, "result": {}, "blob": 0}).encode() + b"\n"
        stdout = _Stream([header])
        stdin = _Stream([])
        process = mock.Mock(returncode=None, stdin=stdin, stdout=stdout)
        with mock.patch.object(client, "_spawn", mock.AsyncMock(return_value=process)):
            with self.assertRaises(NativeError) as caught:
                await client.call("ping")
        self.assertIn("out of order", str(caught.exception))

    async def test_a_timeout_kills_the_worker(self) -> None:
        client = NativeClient(default_timeout=0.01)

        async def slow_line() -> bytes:
            await asyncio.sleep(1)
            return b""

        stdout = mock.Mock()
        stdout.readline = slow_line
        stdin = mock.Mock()
        stdin.write = mock.Mock()
        stdin.drain = mock.AsyncMock()
        process = mock.Mock(returncode=None, stdin=stdin, stdout=stdout)
        kill = mock.AsyncMock()
        with mock.patch.object(client, "_spawn", mock.AsyncMock(return_value=process)), mock.patch.object(
            client, "_kill", kill
        ):
            with self.assertRaises(NativeError) as caught:
                await client.call("capture", uuid="u", timeout=0.01)
        self.assertEqual(caught.exception.kind, "timeout")
        kill.assert_awaited()
