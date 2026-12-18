"""How this package starts its own interpreter.

The macOS app ships a private CPython under
``VMBridge.app/Contents/Resources/python``. ``python -m`` puts the current
directory first on ``sys.path``, so that interpreter, started inside a
checkout, imports the checkout instead of the package installed in the app.
``-P`` and ``PYTHONSAFEPATH`` stop that. ``-P`` has to be set before the
process starts; the variables set here cover child processes.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def interpreter_is_bundled(executable: str | None = None) -> bool:
    """True when ``executable`` is the CPython copied into the app bundle."""

    parts = Path(executable or sys.executable).parts
    for index, part in enumerate(parts):
        if part.endswith(".app") and parts[index + 1 : index + 4] == ("Contents", "Resources", "python"):
            return True
    return False


def module_command(module: str, *, executable: str | None = None) -> list[str]:
    """``python -B -m module``, with ``-P`` when that Python is the bundled one.

    ``-B`` keeps the process from writing ``.pyc`` files next to the source.
    Inside the signed app those files break ``codesign --verify --deep --strict``.
    """

    exe = executable or sys.executable
    argv = [exe, "-B"]
    if interpreter_is_bundled(exe):
        argv.append("-P")
    argv.extend(["-m", module])
    return argv


def isolate_bundled_interpreter() -> None:
    """Keep later child interpreters on the copy inside the app."""

    if not interpreter_is_bundled(sys.executable):
        return
    os.environ["PYTHONSAFEPATH"] = "1"
    os.environ["PYTHONNOUSERSITE"] = "1"
    os.environ.pop("PYTHONPATH", None)
