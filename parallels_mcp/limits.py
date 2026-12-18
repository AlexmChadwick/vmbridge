"""Foreground time budget for MCP tool calls.

Desktop clients drop a tool call that runs longer than about a minute and restart
the server. Every foreground call therefore stays under ``FOREGROUND_LIMIT_S``.
A longer wait is clamped, and the result says so. ``vm_run`` starts a background
job instead of blocking. ``vm_stop`` uses the shorter graceful budget.
"""

from __future__ import annotations

from typing import Any

FOREGROUND_LIMIT_S = 50.0
GRACEFUL_STOP_S = 40.0
# A call that is still working after this is handed to a background job so the
# client is not dropped and the work is not killed.
HANDOFF_AFTER_S = 45.0
# vm_job_list must return inside this, even when Parallels or a guest is slow.
JOB_LIST_BUDGET_S = 40.0
# The copy tools' default timeout. A background copy treats this as "no special limit",
# not as a 10-minute ceiling. prlctl's stdin path is only a few MB/s.
COPY_TIMEOUT_DEFAULT_S = 600.0
BACKGROUND_COPY_LIMIT_S = 6 * 60 * 60.0


def foreground_timeout(requested: float, *, floor: float = 1.0) -> tuple[float, str | None]:
    """Cap a blocking wait. The note is set when the caller's number was longer."""

    asked = float(requested)
    capped = min(max(asked, floor), FOREGROUND_LIMIT_S)
    if asked > FOREGROUND_LIMIT_S:
        note = (
            f"Clamped the timeout to {FOREGROUND_LIMIT_S:.0f}s so this call stays inside the client's limit "
            f"(you asked for {asked:.0f}s)."
        )
        return capped, note
    return max(asked, floor), None


def byte_count(n: int) -> str:
    """``1 byte`` or ``N bytes``. Log lines used to say ``(1 bytes)``."""

    count = int(n)
    unit = "byte" if abs(count) == 1 else "bytes"
    return f"{count} {unit}"


def join_note(message: str, note: str | None) -> str:
    """Append a clamp or handoff note, with a period between the two sentences."""

    text = (message or "").rstrip()
    extra = (note or "").strip()
    if not extra:
        return text
    if not text:
        return extra
    if text[-1] not in ".!?":
        text += "."
    return f"{text} {extra}"


def background_copy_timeout(requested: float) -> float:
    """How long a copy that has already been handed off may run.

    The tool default of 600s used to kill a multi-gigabyte Mac-to-guest copy.
    A caller who sets ``timeout_s`` above that default keeps their number.
    """

    asked = max(1.0, float(requested))
    if asked <= COPY_TIMEOUT_DEFAULT_S:
        return BACKGROUND_COPY_LIMIT_S
    return asked


def outcome_ok(result: Any) -> bool:
    """Whether a finished tool result succeeded.

    A call that returns without raising can still have failed (``vm_run`` returns
    ``ok: false`` and a return code). The activity log uses this, not "the call returned".
    """

    if result is None:
        return True
    if isinstance(result, dict):
        if "ok" in result:
            return bool(result["ok"])
        if "returncode" in result and result["returncode"] is not None:
            return int(result["returncode"]) == 0
        return True
    ok = getattr(result, "ok", None)
    if isinstance(ok, bool):
        return ok
    rc = getattr(result, "returncode", None)
    if isinstance(rc, int):
        return rc == 0
    return True


def outcome_error(result: Any) -> str | None:
    if outcome_ok(result):
        return None
    if isinstance(result, dict):
        detail = result.get("stderr") or result.get("error") or result.get("message")
        rc = result.get("returncode")
    else:
        detail = (
            getattr(result, "stderr", None)
            or getattr(result, "error", None)
            or getattr(result, "message", None)
        )
        rc = getattr(result, "returncode", None)
    text = str(detail).strip() if detail else ""
    if text:
        return text[:1000]
    if rc not in (None, 0):
        return f"exit {rc}"
    return "the command failed"
