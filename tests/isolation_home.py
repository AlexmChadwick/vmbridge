"""VM home folders with config.pvs for guest isolation checks in tests."""

from __future__ import annotations

import atexit
import shutil
import tempfile
from pathlib import Path

_HOMES: list[str] = []
_DEFAULT_OFF: str | None = None


def make_vm_home(*, isolated: int | None = 0) -> str:
    """Return a temp VM home; write config.pvs when ``isolated`` is 0 or 1."""

    home = tempfile.mkdtemp(prefix="vmb-home-")
    _HOMES.append(home)
    if isolated is not None:
        Path(home, "config.pvs").write_text(
            f"<ParallelsVirtualMachine><Settings><IsolatedVm>{isolated}</IsolatedVm></Settings></ParallelsVirtualMachine>",
            encoding="utf-8",
        )
    return home


def default_vm_home() -> str:
    """Shared home with isolation off for fakes that omit an explicit Home path."""

    global _DEFAULT_OFF
    if _DEFAULT_OFF is None:
        _DEFAULT_OFF = make_vm_home(isolated=0)
    return _DEFAULT_OFF


def _cleanup() -> None:
    for home in _HOMES:
        shutil.rmtree(home, ignore_errors=True)


atexit.register(_cleanup)
