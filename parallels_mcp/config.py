"""Environment-backed settings for Parallels Desktop MCP server."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Settings:
    default_vm: str | None

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(default_vm=os.environ.get("PARALLELS_DEFAULT_VM") or os.environ.get("PARALLELS_VM"))
