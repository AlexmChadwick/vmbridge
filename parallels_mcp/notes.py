"""Agent notes that survive snapshot reverts ("a message from the future").

A note lives on the Mac, not in the guest, so when an agent rolls its VM back,
the agent (or its next run) can still read what happened before the revert.
Reverts made through this server add a note automatically.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import secrets
from typing import Any

from .paths import notes_dir

MAX_NOTES = 200
MAX_NOTE_CHARS = 4000


def _path(uuid: str):
    clean = "".join(c for c in uuid.lower() if c.isalnum() or c == "-")
    return notes_dir() / f"{clean}.jsonl"


def add_note(uuid: str, text: str, *, author: str = "agent", kind: str = "note") -> dict[str, Any]:
    text = text.strip()
    if not text:
        raise ValueError("note text must not be empty")
    entry = {
        "id": "note-" + secrets.token_hex(3),
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "author": author,
        "kind": kind,
        "text": text[:MAX_NOTE_CHARS],
    }
    path = _path(uuid)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    _trim(path)
    return entry


def delete_note(uuid: str, note_id: str) -> dict[str, Any]:
    """Remove one note by its id, or by its timestamp for notes written before ids existed."""

    wanted = (note_id or "").strip()
    if not wanted:
        raise ValueError("delete needs a note id (or its timestamp).")
    path = _path(uuid)
    try:
        lines = [line for line in path.read_text(encoding="utf-8").split("\n") if line.strip()]
    except FileNotFoundError as exc:
        raise ValueError(
            f"No note {wanted!r}. agent_notes lists notes by id, or by timestamp when an older note has no id."
        ) from exc
    kept: list[str] = []
    removed: dict[str, Any] | None = None
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            kept.append(line)
            continue
        if removed is None and wanted in {str(item.get("id") or ""), str(item.get("ts") or "")}:
            removed = item
            continue
        kept.append(json.dumps(item, ensure_ascii=False))
    if removed is None:
        raise ValueError(
            f"No note {wanted!r}. agent_notes lists notes by id, or by timestamp when an older note has no id."
        )
    if kept:
        path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    else:
        path.unlink(missing_ok=True)
    return removed


def delete_notes(uuid: str) -> int:
    """Remove every note for this VM. Returns how many lines were stored."""

    path = _path(uuid)
    try:
        lines = [line for line in path.read_text(encoding="utf-8").split("\n") if line.strip()]
    except FileNotFoundError:
        return 0
    path.unlink(missing_ok=True)
    return len(lines)


def read_notes(uuid: str, *, limit: int = 20) -> list[dict[str, Any]]:
    try:
        # split("\n"), not splitlines(): notes may contain U+2028/U+2029/U+0085.
        lines = [line for line in _path(uuid).read_text(encoding="utf-8").split("\n") if line.strip()]
    except FileNotFoundError:
        return []
    notes = []
    for line in lines[-max(1, limit):]:
        try:
            notes.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return notes


def _trim(path) -> None:
    try:
        lines = [line for line in path.read_text(encoding="utf-8").split("\n") if line.strip()]
    except FileNotFoundError:
        return
    if len(lines) > MAX_NOTES * 2:
        path.write_text("\n".join(lines[-MAX_NOTES:]) + "\n", encoding="utf-8")
