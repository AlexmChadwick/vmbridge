"""Secret generation and redaction, with no process arguments or secret results."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import string
import traceback
from typing import Any
from urllib.parse import quote, quote_plus

_known: set[str] = set()
_MIN_NOTED_SECRET = 8


def _redaction_variants(value: str) -> list[str]:
    """Forms of a secret that often appear in errors besides the raw string.

    Standard and URL-safe base64 (with and without padding) are included for
    secrets of 8 characters or more. Shorter values are left out so a short
    token does not redact an ordinary base64 fragment.
    """

    variants = [
        quote(value, safe=""),
        quote(value, safe="/"),
        quote_plus(value),
        json.dumps(value)[1:-1],
    ]
    if len(value) >= _MIN_NOTED_SECRET:
        encoded = value.encode()
        standard = base64.b64encode(encoded).decode("ascii")
        urlsafe = base64.urlsafe_b64encode(encoded).decode("ascii")
        variants.extend((standard, standard.rstrip("="), urlsafe, urlsafe.rstrip("=")))
    return [
        item
        for item in variants
        if item and item != value and len(item) >= _MIN_NOTED_SECRET
    ]


def remember(value: str) -> None:
    if value:
        _known.add(value)
        for item in _redaction_variants(value):
            _known.add(item)


def note_secret(value: str | None) -> None:
    """Remember a secret so later logs and errors can drop it.

    Values shorter than 8 characters are left alone: replacing them would
    punch holes in ordinary words.
    """

    if value and len(value) >= _MIN_NOTED_SECRET:
        remember(value)


def redact(value: Any, seen: set[int] | None = None) -> Any:
    if not _known:
        return value
    if isinstance(value, str):
        for secret in sorted(_known, key=len, reverse=True):
            value = value.replace(secret, "[redacted]")
        return value
    if seen is None:
        seen = set()
    val_id = id(value)
    if val_id in seen:
        return value
    seen.add(val_id)
    if isinstance(value, dict):
        return {k: redact(v, seen) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, seen) for v in value]
    if isinstance(value, tuple):
        return tuple(redact(v, seen) for v in value)
    return value


def generate(length: int = 24) -> str:
    if not 16 <= length <= 128:
        raise ValueError("Password length must be between 16 and 128.")
    groups = (string.ascii_lowercase, string.ascii_uppercase, string.digits, "!@#$%+=_-")
    while True:
        password = "".join(secrets.choice("".join(groups)) for _ in range(length))
        if all(any(c in group for c in password) for group in groups):
            remember(password)
            return password


def fingerprint(password: str, uuid: str) -> str:
    # The random password is the HMAC key. No raw-password digest is exposed.
    return hmac.new(password.encode(), ("VMBridge signin " + uuid).encode(), hashlib.sha256).hexdigest()[:8]


def _redact_record(record: logging.LogRecord) -> None:
    """Drop remembered secrets from a log record, including its traceback.

    The formatter writes ``exc_text`` unchanged once it is set, and rebuilds it
    from ``exc_info`` when it is not. Setting the text and clearing ``exc_info``
    is what keeps a secret in an exception from reaching stderr.
    """

    if not _known:
        return
    if isinstance(record.msg, str):
        record.msg = redact(record.msg)
    if record.args:
        record.args = redact(record.args)
    if record.exc_info and record.exc_info[0] is not None:
        try:
            text = "".join(traceback.format_exception(*record.exc_info))
        except Exception:
            text = record.exc_text or ""
        record.exc_text = redact(text)
        record.exc_info = None
    elif isinstance(record.exc_text, str):
        record.exc_text = redact(record.exc_text)


def install_log_filter() -> None:
    """Redact remembered secrets on every logger, not only the root logger's handlers."""

    current = logging.getLogRecordFactory()
    if getattr(current, "_vmbridge_redacting", False):
        return
    previous = current

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        _redact_record(record)
        return record

    factory._vmbridge_redacting = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)


install_log_filter()
