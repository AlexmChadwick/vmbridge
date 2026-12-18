"""Append-only activity log of everything agents do to VMs.

Every MCP server process, the daemon and the CLI append JSON lines to one shared
file; the native app tails it for its activity feed, menu-bar indicator and
notifications. Arguments are summarised, never logged whole: typed text and
passwords stay out of the log.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
from typing import Any

from .paths import audit_path

MAX_BYTES = 5 * 1024 * 1024
SESSION_ID = secrets.token_hex(4)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ActivityLog:
    def __init__(self, path: Path | None = None, *, max_bytes: int = MAX_BYTES) -> None:
        self._path = path
        self._max_bytes = max_bytes

    @property
    def path(self) -> Path:
        return self._path or audit_path()

    def _rotate_if_needed(self) -> None:
        path = self.path
        try:
            if path.stat().st_size < self._max_bytes:
                return
        except FileNotFoundError:
            return
        try:
            os.replace(path, path.with_name(path.stem + ".1" + path.suffix))
        except OSError:
            pass

    def record(
        self,
        *,
        source: str,
        action: str,
        summary: str,
        ok: bool | None,
        vm_uuid: str | None = None,
        vm_name: str | None = None,
        client: str | None = None,
        error: str | None = None,
        duration_ms: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        event: dict[str, Any] = {
            "ts": _now(),
            "session": SESSION_ID,
            "pid": os.getpid(),
            "source": source,
            "client": client,
            "vm": vm_uuid,
            "vm_name": vm_name,
            "action": action,
            "summary": summary[:500],
        }
        # A started row has not succeeded yet. Leaving ``ok`` out avoids a log
        # line that reads as success before the call finishes.
        if ok is not None:
            event["ok"] = ok
        if error:
            event["error"] = error[:1000]
        if duration_ms is not None:
            event["duration_ms"] = duration_ms
        if detail:
            event["detail"] = detail
        from .credentials import redact

        event = redact(event)
        try:
            line = json.dumps(event, ensure_ascii=False, default=str) + "\n"
            self._rotate_if_needed()
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
        except (OSError, TypeError, ValueError):
            pass  # the log must never break the action it describes
        return event

    def read(self, *, limit: int = 100, vm: str | None = None, source: str | None = None) -> list[dict[str, Any]]:
        """Most recent events last, optionally filtered by VM UUID/name or source."""

        wanted = vm.strip().strip("{}").lower() if vm else None
        events: deque[dict[str, Any]] = deque(maxlen=max(1, limit))
        paths = [self.path.with_name(self.path.stem + ".1" + self.path.suffix), self.path]
        for path in paths:
            try:
                with path.open(encoding="utf-8") as handle:
                    for line in handle:
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if wanted and wanted not in {
                            str(event.get("vm") or "").lower(),
                            str(event.get("vm_name") or "").lower(),
                        }:
                            continue
                        if source and not str(event.get("source", "")).startswith(source):
                            continue
                        events.append(event)
            except FileNotFoundError:
                continue
        return list(events)
