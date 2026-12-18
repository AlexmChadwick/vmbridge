"""Out-of-process host for the Parallels SDK.

The MCP server talks to this worker over stdin/stdout. Each request is one JSON
line; each response is one JSON line followed by ``blob`` raw bytes (screenshots).
Running the SDK here means a native fault costs one respawn instead of the whole
MCP session, and a wedged SDK call can be killed without killing the server.

Run as ``python -m parallels_mcp.native.worker``.
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, BinaryIO

from ..launch import isolate_bundled_interpreter
from .sdk import MOUSE_BUTTONS, Sdk, SdkError, SdkUnavailableError


def _buttons(value: Any) -> int:
    if isinstance(value, int):
        return value
    mask = 0
    for name in value or ():
        try:
            mask |= MOUSE_BUTTONS[str(name).lower()]
        except KeyError as exc:
            raise ValueError(f"unknown mouse button {name!r}") from exc
    return mask


def _mouse(sdk: Sdk, uuid: str, event: dict[str, Any]) -> None:
    buttons = _buttons(event.get("buttons", 0))
    mode = event.get("mode", "absolute")
    if mode == "absolute":
        sdk.mouse_absolute(
            uuid,
            event["x"],
            event["y"],
            buttons,
            int(event.get("scroll_y", 0)),
            int(event.get("scroll_x", 0)),
        )
    elif mode == "relative":
        sdk.mouse_relative(
            uuid,
            event.get("dx", 0),
            event.get("dy", 0),
            buttons,
            int(event.get("scroll_y", 0)),
            int(event.get("scroll_x", 0)),
        )
    elif mode == "event":
        sdk.mouse_event(
            uuid,
            event.get("x", 0),
            event.get("y", 0),
            buttons,
            absolute=bool(event.get("absolute", True)),
            scroll_y_120=int(event.get("scroll_y_120", 0)),
            scroll_x_120=int(event.get("scroll_x_120", 0)),
        )
    else:
        raise ValueError(f"unknown mouse mode {mode!r}")


def _sleep_ms(value: Any) -> None:
    delay = float(value or 0) / 1000.0
    if delay > 0:
        time.sleep(min(delay, 10.0))


def dispatch(sdk: Sdk, op: str, args: dict[str, Any], progress: dict[str, int] | None = None) -> tuple[Any, bytes]:
    """Run one request. ``progress["sent"]`` counts input events delivered so far, so
    a retry after a reconnect resumes at the event that failed instead of replaying."""

    progress = {} if progress is None else progress
    uuid = args.get("uuid", "")
    if op == "ping":
        return {"pid": os.getpid(), "library": sdk.library_path}, b""
    if op == "forget":
        sdk.forget(uuid)
        return None, b""
    if op == "tools_state":
        return sdk.tools_state(uuid), b""
    if op == "display_info":
        return sdk.display_info(uuid), b""
    if op == "screen_size":
        return sdk.screen_size(uuid), b""
    if op == "capture":
        region = args.get("region")
        scale_to = args.get("scale_to")
        data = sdk.capture(
            uuid,
            image_format=args.get("format", "png"),
            quality=int(args.get("quality", -1)),
            region=tuple(region) if region else None,
            scale_to=tuple(scale_to) if scale_to else None,
        )
        return {"bytes": len(data)}, data
    if op == "keys":
        keys = list(args.get("events", ()))
        for index in range(progress.get("sent", 0), len(keys)):
            code, pressed, delay_ms = keys[index]
            sdk.key(uuid, int(code), bool(pressed))
            progress["sent"] = index + 1
            _sleep_ms(delay_ms)
        return {"sent": len(keys)}, b""
    if op == "mouse":
        moves = list(args.get("events", ()))
        for index in range(progress.get("sent", 0), len(moves)):
            _mouse(sdk, uuid, moves[index])
            progress["sent"] = index + 1
            _sleep_ms(moves[index].get("delay_ms", 0))
        return {"sent": len(moves)}, b""
    if op == "set_resolution":
        sdk.set_resolution(uuid, int(args["width"]), int(args["height"]))
        return None, b""
    raise ValueError(f"unknown worker op {op!r}")


def _error(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, SdkError):
        return {"type": "sdk", "message": str(exc), "name": exc.name, "number": exc.number}
    if isinstance(exc, SdkUnavailableError):
        return {"type": "unavailable", "message": str(exc)}
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return {"type": "invalid", "message": f"{type(exc).__name__}: {exc}"}
    return {"type": "internal", "message": f"{type(exc).__name__}: {exc}"}


def serve(inp: BinaryIO, out: BinaryIO) -> None:
    sdk: Sdk | None = None
    try:
        for line in inp:
            if not line.strip():
                continue
            blob = b""
            request: dict[str, Any] = {}
            try:
                request = json.loads(line)
                if sdk is None:
                    sdk = Sdk()
                    sdk.start()
                op = str(request.get("op", ""))
                args = request.get("args") or {}
                progress: dict[str, int] = {}
                try:
                    result, blob = dispatch(sdk, op, args, progress)
                except SdkError as exc:
                    # A dropped display link is routine (VM restarted, resumed, or
                    # its window reopened). Reconnect once and carry on from the event
                    # that failed: the ones before it already reached the guest.
                    if not exc.reconnectable or not args.get("uuid"):
                        raise
                    sdk.forget(args["uuid"])
                    result, blob = dispatch(sdk, op, args, progress)
                response = {"id": request.get("id"), "ok": True, "result": result}
            except Exception as exc:  # reported to the client, never fatal here
                response = {"id": request.get("id"), "ok": False, "error": _error(exc)}
                blob = b""
            response["blob"] = len(blob)
            out.write(json.dumps(response).encode("utf-8") + b"\n")
            if blob:
                out.write(blob)
            out.flush()
    finally:
        if sdk is not None:
            try:
                sdk.close()
            except Exception:
                pass


def main() -> None:
    isolate_bundled_interpreter()
    # Keep a private copy of stdout for the protocol and point fd 1 at stderr, so
    # anything the native library prints cannot corrupt the frame stream.
    protocol_fd = os.dup(1)
    os.dup2(2, 1)
    out = os.fdopen(protocol_fd, "wb", buffering=0)
    serve(sys.stdin.buffer, out)


if __name__ == "__main__":
    main()
