"""The subprocess boundary for the Parallels command-line tools.

This module deliberately accepts argv elements, never a shell command string.
Keeping process creation here makes the host-side security boundary small and
auditable before guest execution is added.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import time
from typing import Any

from .credentials import redact

logger = logging.getLogger("parallels_mcp.prl")


class PrlError(RuntimeError):
    """Base error for failures talking to Parallels Desktop."""


class PrlTimeoutError(PrlError):
    """Raised when a Parallels command does not finish in time."""


class PrlOutputError(PrlError):
    """Raised when a command claims JSON output but returns invalid JSON."""


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Captured result of one argv-based Parallels command."""

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


@dataclass(frozen=True, slots=True)
class BinaryCommandResult:
    """Captured binary result of one argv-based Parallels command."""

    args: tuple[str, ...]
    returncode: int
    stdout_bytes: bytes
    stderr_bytes: bytes

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def describe_argv(argv: tuple[str, ...] | list[str], *, limit: int = 160) -> str:
    """A loggable summary of a command line.

    Guest commands carry scripts, file chunks and text an agent typed; error
    messages end up in tool replies and the activity log, so long or multi-line
    arguments are shown by size only.
    """

    words = []
    for arg in argv:
        words.append(f"<{len(arg)} chars>" if len(arg) > 60 or "\n" in arg else arg)
    text = " ".join(words)
    return text if len(text) <= limit else text[: limit - 1] + "…"


class PrlCommandError(PrlError):
    """Raised for a non-zero Parallels command result."""

    def __init__(self, result: CommandResult | BinaryCommandResult) -> None:
        if isinstance(result, BinaryCommandResult):
            detail = result.stderr_bytes.decode(errors="replace").strip() or "no error output"
        else:
            detail = result.stderr.strip() or result.stdout.strip() or "no error output"
        command = redact(describe_argv(result.args))
        detail = redact(detail)
        logger.debug("Parallels failure: %s: %s", command, detail)
        super().__init__(
            f"Parallels command failed with exit code {result.returncode}: "
            f"{command}: {detail}"
        )
        self.result = result
        self.detail = detail


def friendly_error(detail: str) -> str:
    text = detail.lower()
    if "permission denied" in text or "access is denied" in text or "operation not permitted" in text:
        return "Permission denied in the guest. Choose a writable location or allow administrator commands."
    if transient_error(detail):
        return "Parallels is temporarily busy or its guest connection is restarting. Try again shortly."
    if "not running" in text or "stopped" in text:
        return "The VM is stopped or still changing power state. Check vm_status, then start or resume it."
    return "Parallels could not complete the operation. Check the VM state and the VMBridge debug log."


def transient_error(detail: str) -> bool:
    return any(p in detail.lower() for p in (
        "prljob_getresult", "prljob_getretcode", "virtual machine is busy",
        "operation is in progress", "action is in progress", "temporarily unavailable",
    ))


async def run_argv(
    executable: str,
    *args: str,
    timeout: float = 30.0,
    stdin: str | bytes | None = None,
) -> CommandResult:
    """Run one executable with explicit argv and capture both output streams."""

    if timeout <= 0:
        raise ValueError("timeout must be greater than zero")

    argv = (executable, *args)
    t0 = time.monotonic()
    logger.debug("Executing: %s", describe_argv(argv))
    stdin_kwargs = {"stdin": asyncio.subprocess.PIPE} if stdin is not None else {}
    input_bytes = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **stdin_kwargs,
        )
    except FileNotFoundError as exc:
        raise PrlError(f"Parallels executable not found: {executable!r}") from exc
    except OSError as exc:
        raise PrlError(f"Could not start Parallels executable {executable!r}: {exc}") from exc

    try:
        communicate_kwargs = {"input": input_bytes} if input_bytes is not None else {}
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(**communicate_kwargs), timeout=timeout
        )
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.communicate()
        raise PrlTimeoutError(
            f"Parallels command timed out after {timeout:.1f}s: {describe_argv(argv)}"
        ) from exc

    elapsed = time.monotonic() - t0
    logger.debug("Finished %s in %.3fs (returncode: %d)", argv[0], elapsed, process.returncode)
    return CommandResult(
        args=argv,
        returncode=process.returncode,
        stdout=stdout_bytes.decode(errors="replace"),
        stderr=stderr_bytes.decode(errors="replace"),
    )


async def _stream_stdio(
    process: asyncio.subprocess.Process,
    *,
    stdin_path: Path | None,
    on_stdin: Callable[[int], None] | None,
) -> tuple[bytes, bytes]:
    """Feed a file to stdin in chunks and read both output pipes.

    Reading and writing happen together. A large stdin would fill the pipe and stall
    if stdout were left unread until the end.
    """

    async def pump_in() -> None:
        if process.stdin is None:
            return
        try:
            if stdin_path is not None:
                with stdin_path.open("rb") as handle:
                    while True:
                        chunk = await asyncio.to_thread(handle.read, 1024 * 1024)
                        if not chunk:
                            break
                        process.stdin.write(chunk)
                        await process.stdin.drain()
                        if on_stdin is not None:
                            on_stdin(len(chunk))
        finally:
            process.stdin.close()

    async def pump_out(stream: asyncio.StreamReader | None) -> bytes:
        if stream is None:
            return b""
        return await stream.read()

    _, stdout_bytes, stderr_bytes = await asyncio.gather(
        pump_in(),
        pump_out(process.stdout),
        pump_out(process.stderr),
    )
    await process.wait()
    return stdout_bytes, stderr_bytes


async def run_argv_binary(
    executable: str,
    *args: str,
    timeout: float = 30.0,
    stdin: str | bytes | None = None,
    stdin_path: Path | None = None,
    on_stdin: Callable[[int], None] | None = None,
) -> BinaryCommandResult:
    """Run one executable with explicit argv and capture raw bytes.

    ``stdin_path`` streams that file in 1 MiB chunks. ``stdin`` still passes the
    whole buffer, for short payloads and tests.
    """

    if timeout <= 0:
        raise ValueError("timeout must be greater than zero")
    if stdin is not None and stdin_path is not None:
        raise ValueError("pass stdin or stdin_path, not both")

    argv = (executable, *args)
    t0 = time.monotonic()
    logger.debug("Executing (binary): %s", describe_argv(argv))
    use_stdin = stdin is not None or stdin_path is not None
    stdin_kwargs = {"stdin": asyncio.subprocess.PIPE} if use_stdin else {}
    input_bytes = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **stdin_kwargs,
        )
    except FileNotFoundError as exc:
        raise PrlError(f"Parallels executable not found: {executable!r}") from exc
    except OSError as exc:
        raise PrlError(f"Could not start Parallels executable {executable!r}: {exc}") from exc

    try:
        if stdin_path is not None:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                _stream_stdio(process, stdin_path=stdin_path, on_stdin=on_stdin),
                timeout=timeout,
            )
        else:
            communicate_kwargs = {"input": input_bytes} if input_bytes is not None else {}
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(**communicate_kwargs), timeout=timeout
            )
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.communicate()
        raise PrlTimeoutError(
            f"Parallels command timed out after {timeout:.1f}s: {describe_argv(argv)}"
        ) from exc

    elapsed = time.monotonic() - t0
    logger.debug("Finished (binary) %s in %.3fs (returncode: %d)", argv[0], elapsed, process.returncode)
    return BinaryCommandResult(
        args=argv,
        returncode=process.returncode,
        stdout_bytes=stdout_bytes,
        stderr_bytes=stderr_bytes,
    )


async def run_prlctl(
    *args: str,
    timeout: float = 30.0,
    executable: str = "prlctl",
    stdin: str | bytes | None = None,
) -> CommandResult:
    """Run ``prlctl`` with an explicit argv."""

    deadline = time.monotonic() + timeout
    for attempt in range(3):
        result = await run_argv(executable, *args, timeout=max(0.1, deadline - time.monotonic()), stdin=stdin)
        # Retry only errors known to occur before a guest action starts.
        if result.ok or result.stdout.strip() or not transient_error(result.stderr) or attempt == 2:
            return result
        delay = 0.2 * (attempt + 1)
        if time.monotonic() + delay >= deadline:
            return result
        await asyncio.sleep(delay)
    return result


async def run_prlctl_binary(
    *args: str,
    timeout: float = 30.0,
    executable: str = "prlctl",
    stdin: str | bytes | None = None,
    stdin_path: Path | None = None,
    on_stdin: Callable[[int], None] | None = None,
) -> BinaryCommandResult:
    """Run ``prlctl`` and capture raw binary stdout/stderr."""

    return await run_argv_binary(
        executable, *args, timeout=timeout, stdin=stdin, stdin_path=stdin_path, on_stdin=on_stdin
    )


async def run_prlctl_json(*args: str, timeout: float = 30.0) -> Any:
    """Run ``prlctl`` and decode its JSON stdout, preserving CLI failures."""

    result = await run_prlctl(*args, timeout=timeout)
    if not result.ok:
        raise PrlCommandError(result)

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PrlOutputError(
            f"Parallels returned invalid JSON for {' '.join(result.args)}: {exc}"
        ) from exc
