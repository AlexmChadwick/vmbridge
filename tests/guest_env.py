"""Minimal guest PATH stubs so script tests do not depend on the host."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass
class StubPath:
    """A temporary directory on PATH with no real desktop tools."""

    directory: str

    def environ(self, **extra: str) -> dict[str, str]:
        base = {"PATH": self.directory, "HOME": "/tmp", "LANG": "C.UTF-8"}
        base.update(extra)
        return base

    def cleanup(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)

    def link_tool(self, name: str, target: str) -> None:
        dest = Path(self.directory) / name
        if dest.exists():
            dest.unlink()
        dest.symlink_to(target)

    def with_shell_and_python(self, *, python: str | None = None) -> None:
        """Expose bash and python3 without adding /usr/bin (where wmctrl and xclip live)."""

        bash = shutil.which("bash") or "/bin/bash"
        if os.path.isfile(bash):
            self.link_tool("bash", bash)
        interpreter = python or sys.executable
        self.link_tool("python3", interpreter)


def empty_tool_path() -> StubPath:
    """Return a PATH containing no wl-clipboard, xclip, wmctrl, or system /usr/bin."""

    return StubPath(tempfile.mkdtemp(prefix="vmb-empty-bin-"))
