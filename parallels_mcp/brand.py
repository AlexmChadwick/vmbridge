"""VMBridge for Parallels Desktop.

Parallels is a registered trademark of Parallels International GmbH.
VMBridge is not affiliated with or endorsed by Parallels.

Rename nothing here without ``macos/Sources/ParallelsProMCP/App/Brand.swift``.
"""

from __future__ import annotations

import os

PRODUCT_NAME = "VMBridge"
TAGLINE = "for Parallels Desktop"
TRADEMARK_NOTICE = (
    "Parallels is a registered trademark of Parallels International GmbH. "
    "VMBridge is not affiliated with or endorsed by Parallels."
)

# Distribution name. This replaced "parallels-pro-mcp-server", which is
# upstream's PyPI project and must not be published by this fork. Keep in sync
# with the ``name`` field in pyproject.toml.
DISTRIBUTION_NAME = "vmbridge"

# Primary command. The older names stay as console-script aliases.
CLI_COMMAND = "vmbridge"
CLI_ALIASES = ("guest-vm-agents", "parallels-pro-mcp")

# Public site. The custom domain is the default, and Cloudflare Pages is an
# alternative. Override with VMBRIDGE_SITE_URL.
DEFAULT_SITE_URL = "https://vmbridge.app"
ALTERNATE_SITE_URL = "https://vmbridge.pages.dev"
ENV_SITE_URL = "VMBRIDGE_SITE_URL"

REPO_URL = "https://github.com/AlexmChadwick/vmbridge"


def first_env(*names: str) -> str:
    """First non-empty environment value, in the order given."""

    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def site_url() -> str:
    """Public site origin, without a trailing slash."""

    return (first_env(ENV_SITE_URL) or DEFAULT_SITE_URL).rstrip("/")
