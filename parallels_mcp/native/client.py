"""Async client for the out-of-process SDK worker."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import sys
from typing import Any

from ..launch import interpreter_is_bundled, module_command

logger = logging.getLogger("parallels_mcp.native")


class NativeError(RuntimeError):
    """The SDK worker reported a failure."""

    def __init__(self, message: str, *, kind: str = "internal", name: str | None = None, number: int | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.name = name
        self.number = number


class NativeUnavailableError(NativeError):
    """The Parallels SDK could not be loaded on this host."""


class NativeClient:
    """Owns one worker process and serializes requests to it.

    The worker is started lazily and restarted after a crash or a timeout. Input
    requests are never retried here: if the worker died mid-request we cannot know
    whether the click landed, so the caller gets the error instead.
    """

    def __init__(self, *, python: str | None = None, default_timeout: float = 30.0) -> None:
        self._python = python or sys.executable
        self._default_timeout = default_timeout
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._ids = itertools.count(1)
        self._unavailable: str | None = None

    @property
    def unavailable_reason(self) -> str | None:
        return self._unavailable

    async def _spawn(self) -> asyncio.subprocess.Process:
        if self._process is not None and self._process.returncode is None:
            return self._process
        env = dict(os.environ)
        env.setdefault("PYTHONUNBUFFERED", "1")
        if interpreter_is_bundled(self._python):
            env["PYTHONSAFEPATH"] = "1"
            env["PYTHONNOUSERSITE"] = "1"
            env.pop("PYTHONPATH", None)
        debug = os.environ.get("VMBRIDGE_DEBUG", os.environ.get("PARALLELS_MCP_DEBUG", "")).lower() in {"1", "true", "yes", "debug"}
        argv = module_command("parallels_mcp.native.worker", executable=self._python)
        self._process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=None if debug else asyncio.subprocess.DEVNULL,
            env=env,
        )
        logger.debug("Started SDK worker pid %s", self._process.pid)
        return self._process

    async def _kill(self) -> None:
        process, self._process = self._process, None
        if process is None or process.returncode is not None:
            return
        process.kill()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:  # pragma: no cover - kill is not ignorable
            pass

    async def call(self, op: str, *, timeout: float | None = None, **args: Any) -> tuple[Any, bytes]:
        if self._unavailable:
            raise NativeUnavailableError(self._unavailable, kind="unavailable")
        async with self._lock:
            process = await self._spawn()
            assert process.stdin is not None and process.stdout is not None
            request_id = next(self._ids)
            payload = json.dumps({"id": request_id, "op": op, "args": args}).encode("utf-8") + b"\n"
            try:
                process.stdin.write(payload)
                await process.stdin.drain()
                header_line = await asyncio.wait_for(
                    process.stdout.readline(), timeout=timeout or self._default_timeout
                )
                if not header_line:
                    raise NativeError("Parallels SDK worker exited unexpectedly", kind="crash")
                header = json.loads(header_line)
                blob = b""
                if header.get("blob"):
                    blob = await asyncio.wait_for(
                        process.stdout.readexactly(int(header["blob"])), timeout=timeout or self._default_timeout
                    )
            except asyncio.TimeoutError as exc:
                await self._kill()
                raise NativeError(
                    f"Parallels SDK worker timed out during {op!r}; it has been restarted", kind="timeout"
                ) from exc
            except (BrokenPipeError, ConnectionResetError, asyncio.IncompleteReadError, json.JSONDecodeError) as exc:
                await self._kill()
                raise NativeError(f"Parallels SDK worker failed during {op!r}: {exc}", kind="crash") from exc
            except BaseException:
                # Cancelled (or anything else) mid-request: the worker may still answer
                # this request later, so its stream is out of step. Start fresh.
                await asyncio.shield(self._kill())
                raise

            if header.get("id") != request_id:
                await self._kill()
                raise NativeError("Parallels SDK worker answered out of order; it has been restarted", kind="crash")
            if header.get("ok"):
                return header.get("result"), blob
            error = header.get("error") or {}
            kind = error.get("type", "internal")
            message = error.get("message", "unknown SDK worker error")
            if kind == "unavailable":
                self._unavailable = message
                raise NativeUnavailableError(message, kind=kind)
            raise NativeError(message, kind=kind, name=error.get("name"), number=error.get("number"))

    async def close(self) -> None:
        # Wait for an in-flight request (bounded) instead of killing it mid-input.
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=30)
            acquired = True
        except asyncio.TimeoutError:
            acquired = False
        try:
            await self._close_process()
        finally:
            if acquired:
                self._lock.release()

    async def _close_process(self) -> None:
        process, self._process = self._process, None
        if process is None or process.returncode is not None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
            await asyncio.wait_for(process.wait(), timeout=5)
        except (asyncio.TimeoutError, BrokenPipeError, ConnectionResetError):
            process.kill()
