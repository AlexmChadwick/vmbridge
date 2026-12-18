"""Native Parallels SDK access (display, mouse, keyboard), isolated in a worker process."""

from .client import NativeClient, NativeError, NativeUnavailableError

__all__ = ["NativeClient", "NativeError", "NativeUnavailableError"]
