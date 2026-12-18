"""One-click "Add to Claude Code / Codex / Gemini / Cursor / ..." support.

This module knows, for every supported coding agent, where its MCP configuration
lives on macOS, Windows and Linux, what one server entry looks like (stdio and
remote streamable HTTP with headers), how to merge an entry into an existing config
file without disturbing anything else, and which CLI (if any) can do the same thing.

Two ways of registering this server are supported:

* **Host (macOS)**: a stdio server, ``command`` = the ``parallels-pro-mcp`` executable.
* **Guest (inside a VM)**: a remote streamable-HTTP server plus an ``Authorization``
  header.  The caller writes the file inside the guest through a remote exec, so everything
  needed for that mode is *pure*: ``config_path`` / ``merge_config`` / ``plan_connect`` take the
  guest OS, home directory and the current file text as arguments and never touch the local
  filesystem.

Host helpers (``detect_agents``, ``is_configured``, ``plan_connect_host``, ``apply_plan``) do touch
the local filesystem, but only through the ``home`` they are given (environment overrides such as
``CLAUDE_CONFIG_DIR`` are honoured only when ``home`` is ``None``, i.e. the real home).

Typical host flow::

    plan = plan_connect_host("claude-code", DEFAULT_SERVER_NAME, StdioServer("/opt/pp/parallels-pro-mcp", []))
    print(await apply_plan(plan))

Typical guest flow (``text`` is the file content read inside the guest, or ``None``)::

    plan = plan_connect("cursor", "parallels", HttpServer(url, {"Authorization": "Bearer ..."}),
                        os_family="windows", home=r"C:\\Users\\me", existing_text=text,
                        prefer_cli=False, cli_available=False)
    # write plan.edits[0].content to plan.edits[0].path inside the guest

How plans are meant to be used: when ``plan.commands`` is non-empty, run them in order; if one fails,
``plan.edits`` (always present when the config file is editable) is the fallback.  ``apply_plan`` does
exactly that on the host.  Secrets (bearer tokens, env values) are never part of ``plan.summary`` and
are masked in ``repr()`` of every public dataclass.

Every config format below was checked against the vendor's current documentation (October 2026) and,
where the CLI exists on the development Mac, against the real CLI run in a throwaway home directory.
The source URL sits next to each implementation.
"""

from __future__ import annotations

import asyncio
import copy
import glob
import json
import ntpath
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

try:  # stdlib on 3.11+; only used to double-check our own output, never required
    import tomllib as _tomllib
except ModuleNotFoundError:  # Python 3.10
    _tomllib = None

__all__ = [
    "AGENTS",
    "DEFAULT_SERVER_NAME",
    "AgentSpec",
    "Command",
    "ConfigError",
    "ConnectError",
    "ConnectPlan",
    "FileEdit",
    "HttpServer",
    "OsFamily",
    "Server",
    "StdioServer",
    "apply_plan",
    "config_path",
    "config_path_candidates",
    "detect_agents",
    "find_cli",
    "is_configured",
    "merge_config",
    "plan_connect",
    "plan_connect_host",
    "plan_disconnect",
    "plan_disconnect_host",
    "read_config_text",
    "render_entry",
    "resolve_config_path",
]

DEFAULT_SERVER_NAME = "parallels"

OsFamily = Literal["macos", "windows", "linux"]
_OS_FAMILIES = ("macos", "windows", "linux")


# ---------------------------------------------------------------------------
# Public data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StdioServer:
    """A local stdio MCP server: the agent spawns ``command args...``."""

    command: str
    args: list[str]
    env: dict[str, str] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class HttpServer:
    """A remote streamable-HTTP MCP server, optionally with static headers."""

    url: str
    headers: dict[str, str] = field(default_factory=dict, repr=False)


Server = StdioServer | HttpServer


@dataclass(frozen=True)
class AgentSpec:
    id: str
    name: str
    supports_stdio: bool
    supports_http: bool
    docs_url: str
    notes: str  # e.g. "Restart the agent after adding."
    cli: str | None = None  # CLI binary that plans use (probe for it to set ``cli_available``)


@dataclass(frozen=True)
class FileEdit:
    """Full new content of a config file (already merged with what was there).

    ``content`` is text that must be written as UTF-8 without a BOM; line endings follow the existing file.
    """

    path: str
    content: str = field(repr=False)

    def __repr__(self) -> str:  # never dump a config file (it may hold a token) into a log
        return f"FileEdit(path={self.path!r}, content=<{len(self.content)} chars>)"


# CLI flags whose value is a secret ("--header 'Authorization: Bearer x'", "--env KEY=x") and the
# separator between the name and the value.
_SECRET_FLAGS = {"--header": ":", "-H": ":", "--env": "=", "-e": "="}


@dataclass(frozen=True)
class Command:
    """One argv (no shell) to run; ``argv[0]`` is the bare CLI name, e.g. ``claude``."""

    argv: list[str]

    def secrets(self) -> list[str]:
        """Values that must not appear in logs: header values and env values."""
        found: list[str] = []
        for i, arg in enumerate(self.argv[:-1]):
            if arg == "--":
                break
            sep = _SECRET_FLAGS.get(arg)
            nxt = self.argv[i + 1]
            if sep and sep in nxt:
                value = nxt.split(sep, 1)[1].strip()
                if value:
                    found.append(value)
        return found

    def redacted(self) -> str:
        """The command as a shell-quoted string with secret values masked."""
        shown: list[str] = []
        argv = self.argv
        skip_rest = False
        for i, arg in enumerate(argv):
            if skip_rest:
                shown.append(arg)
                continue
            if arg == "--":
                skip_rest = True
                shown.append(arg)
                continue
            prev = argv[i - 1] if i else ""
            sep = _SECRET_FLAGS.get(prev)
            if sep and sep in arg:
                shown.append(arg.split(sep, 1)[0] + sep + (" " if sep == ":" else "") + "***")
            else:
                shown.append(arg)
        return shlex.join(shown)

    def to_shell(self, os_family: OsFamily = "macos") -> str:
        """One command line for a guest that runs it through a shell (POSIX quoting, or Windows ``CommandLineToArgvW``
        quoting for ``windows``).  It contains the real secrets: log :meth:`redacted` instead."""
        if os_family == "windows":
            return subprocess.list2cmdline(self.argv)
        return shlex.join(self.argv)

    def __repr__(self) -> str:
        return f"Command({self.redacted()!r})"


@dataclass(frozen=True)
class ConnectPlan:
    """What to do to add (or remove) the server for one agent.

    ``commands`` (when non-empty) are the preferred way; ``edits`` are the file-based way and double as
    the fallback if a command fails.  ``server``/``action`` let :func:`apply_plan` re-merge against the
    file as it is at apply time instead of overwriting it with a stale copy.
    """

    agent: str
    server_name: str
    commands: list[Command]
    edits: list[FileEdit]
    summary: str
    action: Literal["connect", "disconnect"] = "connect"
    server: Server | None = field(default=None, repr=False)
    warnings: list[str] = field(default_factory=list)


class ConnectError(Exception):
    """Applying a plan failed (CLI error, timeout, unwritable file...)."""


class ConfigError(ValueError):
    """An existing config file cannot be edited safely (invalid syntax, unexpected layout)."""


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _validate_name(server_name: str) -> None:
    _require(
        isinstance(server_name, str) and bool(_NAME_RE.match(server_name)),
        f"invalid server name {server_name!r}: use letters, digits, '-' and '_' (max 64, starting with a letter or digit)",
    )


def _validate_server(server: Server) -> None:
    if isinstance(server, StdioServer):
        _require(isinstance(server.command, str) and bool(server.command.strip()), "stdio server needs a command")
        _require(not _CONTROL_RE.search(server.command), "command contains control characters")
        _require(not server.command.lstrip().startswith("-"), "command must not start with '-'")
        _require(
            isinstance(server.args, (list, tuple)) and all(isinstance(a, str) and "\x00" not in a for a in server.args),
            "args must be a list of strings",
        )
        for key, value in server.env.items():
            _require(bool(_ENV_KEY_RE.match(key)), f"invalid environment variable name {key!r}")
            _require(isinstance(value, str) and "\x00" not in value, f"invalid value for environment variable {key}")
    elif isinstance(server, HttpServer):
        _require(isinstance(server.url, str) and bool(re.match(r"^https?://\S+$", server.url)), "url must be an http(s) URL")
        _require(not _CONTROL_RE.search(server.url), "url contains control characters")
        for key, value in server.headers.items():
            _require(bool(_HEADER_NAME_RE.match(key)), f"invalid header name {key!r}")
            _require(isinstance(value, str) and not _CONTROL_RE.search(value), f"invalid value for header {key}")
    else:
        raise ValueError(f"unsupported server type {type(server).__name__}")


# ---------------------------------------------------------------------------
# Entry renderers: one server -> the dict that agent expects
# ---------------------------------------------------------------------------


def _with_headers(entry: dict, headers: dict[str, str], key: str = "headers") -> dict:
    if headers:
        entry[key] = dict(headers)
    return entry


def _plain_stdio(server: StdioServer) -> dict:
    return {"command": server.command, "args": list(server.args), "env": dict(server.env)}


def _compact_stdio(server: StdioServer) -> dict:
    """Like ``_plain_stdio`` but without empty args/env (TOML configs and a few others)."""
    entry: dict[str, Any] = {"command": server.command}
    if server.args:
        entry["args"] = list(server.args)
    if server.env:
        entry["env"] = dict(server.env)
    return entry


# Claude Code writes ``{"type", "command", "args", "env"}`` / ``{"type", "url", "headers"}``.
# Source: https://code.claude.com/docs/en/mcp  (shapes confirmed with `claude mcp add` v2.1.236).
def _render_claude_code(server: Server) -> dict:
    if isinstance(server, StdioServer):
        return {"type": "stdio", **_plain_stdio(server)}
    return _with_headers({"type": "http", "url": server.url}, server.headers)


# Claude Desktop's config file only documents local stdio servers; Anthropic routes remote servers through
# Settings > Connectors (brokered from their cloud, so a private 10.x guest URL cannot use it).  The documented
# bridge for a remote server with headers is `npx mcp-remote <url> --header ...`; header values go through
# env vars because Claude Desktop on Windows mangles spaces inside args (mcp-remote README).
# Sources: https://modelcontextprotocol.io/docs/develop/connect-local-servers
#          https://modelcontextprotocol.io/docs/develop/connect-remote-servers
#          https://github.com/geelen/mcp-remote
def _render_claude_desktop(server: Server) -> dict:
    if isinstance(server, StdioServer):
        return _plain_stdio(server)
    args = ["-y", "mcp-remote", server.url]
    env: dict[str, str] = {}
    for header, value in server.headers.items():
        var = "MCP_HEADER_" + re.sub(r"[^A-Za-z0-9]+", "_", header).strip("_").upper()
        while var in env:
            var += "_X"
        env[var] = value
        args += ["--header", f"{header}:${{{var}}}"]
    if server.url.startswith("http://"):
        args.append("--allow-http")  # mcp-remote refuses plain HTTP unless told the network is trusted
    return {"command": "npx", "args": args, "env": env}


# Codex: ~/.codex/config.toml, [mcp_servers.<name>] with command/args/env (env as a sub-table, exactly what
# `codex mcp add` writes) or url + http_headers for streamable HTTP.  `codex mcp add` cannot set static
# headers (only --bearer-token-env-var), so remote entries are always written to the file.
# Source: https://learn.chatgpt.com/docs/extend/mcp?surface=cli  (was https://developers.openai.com/codex/mcp)
def _render_codex(server: Server) -> dict:
    if isinstance(server, StdioServer):
        return _compact_stdio(server)
    return _with_headers({"url": server.url}, server.headers, "http_headers")


# Gemini CLI: ~/.gemini/settings.json `mcpServers`; stdio = command/args/env, streamable HTTP = `httpUrl` + `headers`.
# `httpUrl` is flagged deprecated in favour of `url` + `type: "http"` on main, but still honoured by every version,
# whereas older releases would treat a bare `url` as SSE.
# Sources: https://geminicli.com/docs/tools/mcp-server/
#          https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md
def _render_gemini(server: Server) -> dict:
    if isinstance(server, StdioServer):
        return _plain_stdio(server)
    return _with_headers({"httpUrl": server.url}, server.headers)


# Antigravity (IDE, 2.0 and `agy` CLI share it): ~/.gemini/config/mcp_config.json; remote servers use `serverUrl`
# ("legacy fields like url or httpUrl aren't supported").  Shapes confirmed with `agy mcp add`.
# Source: https://antigravity.google/docs/mcp
def _render_antigravity(server: Server) -> dict:
    if isinstance(server, StdioServer):
        return _plain_stdio(server)
    return _with_headers({"serverUrl": server.url}, server.headers)


# Cursor: ~/.cursor/mcp.json; `command/args/env` or `url` + `headers` (no `type` for remote servers).
# Source: https://cursor.com/docs/context/mcp
def _render_cursor(server: Server) -> dict:
    if isinstance(server, StdioServer):
        return _plain_stdio(server)
    return _with_headers({"url": server.url}, server.headers)


# VS Code: user-profile mcp.json, top-level `servers`, `type` is required ("stdio" | "http").
# Source: https://code.visualstudio.com/docs/copilot/reference/mcp-configuration
def _render_vscode(server: Server) -> dict:
    if isinstance(server, StdioServer):
        return {"type": "stdio", **_plain_stdio(server)}
    return _with_headers({"type": "http", "url": server.url}, server.headers)


# Windsurf (now Devin Desktop): legacy ~/.codeium/windsurf/mcp_config.json; remote servers use `serverUrl`.
# Source: https://docs.devin.ai/desktop/cascade/mcp
def _render_windsurf(server: Server) -> dict:
    if isinstance(server, StdioServer):
        return _plain_stdio(server)
    return _with_headers({"serverUrl": server.url}, server.headers)


# Devin CLI / Devin Local (the agent in Devin Desktop): ~/.config/devin/mcp_config.json, `url` (+ `transport`,
# default "http" = streamable HTTP) + `headers`.
# Source: https://docs.devin.ai/cli/extensibility/mcp/configuration
def _render_devin(server: Server) -> dict:
    if isinstance(server, StdioServer):
        return _plain_stdio(server)
    return _with_headers({"url": server.url}, server.headers)


# Cline: cline_mcp_settings.json; remote servers need an explicit `"type": "streamableHttp"` (default is legacy SSE).
# Source: https://docs.cline.bot/mcp/configuring-mcp-servers
def _render_cline(server: Server) -> dict:
    if isinstance(server, StdioServer):
        return _plain_stdio(server)
    return _with_headers({"type": "streamableHttp", "url": server.url}, server.headers)


# Grok Build: ~/.grok/config.toml, [mcp_servers.<name>] with command/args/env or url + headers (sub-tables, exactly
# what `grok mcp add` writes).
# Source: https://docs.x.ai/build/features/mcp-servers
#         https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/07-mcp-servers.md
def _render_grok(server: Server) -> dict:
    if isinstance(server, StdioServer):
        return _compact_stdio(server)
    return _with_headers({"url": server.url}, server.headers)


# OpenCode: opencode.json(c) `mcp`; local servers take `command` as ONE array and `environment`; remote servers
# take `url` + `headers`.
# Source: https://opencode.ai/docs/mcp-servers/
def _render_opencode(server: Server) -> dict:
    if isinstance(server, StdioServer):
        entry: dict[str, Any] = {"type": "local", "command": [server.command, *server.args], "enabled": True}
        if server.env:
            entry["environment"] = dict(server.env)
        return entry
    return _with_headers({"type": "remote", "url": server.url, "enabled": True}, server.headers)


# Kiro: mcpServers with command/args/env or url + headers (remote must be HTTPS, or HTTP for localhost).
# Source: https://kiro.dev/docs/mcp/configuration/
def _render_kiro(server: Server) -> dict:
    if isinstance(server, StdioServer):
        return _plain_stdio(server)
    return _with_headers({"url": server.url}, server.headers)


# Zed: settings.json `context_servers`; flat command/args/env or url + headers.
# Source: https://zed.dev/docs/ai/mcp
def _render_zed(server: Server) -> dict:
    if isinstance(server, StdioServer):
        return _plain_stdio(server)
    return _with_headers({"url": server.url}, server.headers)


# GitHub Copilot CLI (and the portable user file VS Code's Agent Host reads): ~/.copilot/mcp-config.json,
# `type` "local"|"http" and a `tools` filter.  Shapes confirmed with `copilot mcp add` v1.0.70.
# Source: https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers
def _render_copilot(server: Server) -> dict:
    if isinstance(server, StdioServer):
        entry: dict[str, Any] = {"type": "local", "command": server.command, "args": list(server.args)}
        if server.env:
            entry["env"] = dict(server.env)
        entry["tools"] = ["*"]
        return entry
    return _with_headers({"type": "http", "url": server.url}, server.headers) | {"tools": ["*"]}


# ---------------------------------------------------------------------------
# CLIs: argv builders.  Each returns a list of argvs (usually one) or ``None`` when the CLI cannot express
# the server (the file edit is used instead).
# ---------------------------------------------------------------------------


def _kv_flags(flag: str, mapping: dict[str, str], sep: str) -> list[str]:
    out: list[str] = []
    for key, value in mapping.items():
        out += [flag, f"{key}{sep}{value}"]
    return out


# `--env` is variadic in Claude Code's CLI: it swallows the server name if nothing sits between them, so `--env`
# goes first and `--transport` follows it (the docs' own example does this).  Verified against `claude` 2.1.236.
# Source: https://code.claude.com/docs/en/mcp
def _claude_add(name: str, server: Server) -> list[list[str]] | None:
    if isinstance(server, StdioServer):
        return [
            ["claude", "mcp", "add", *_kv_flags("--env", server.env, "="), "--transport", "stdio", "--scope", "user", name, "--", server.command, *server.args]
        ]
    return [["claude", "mcp", "add", "--transport", "http", "--scope", "user", name, server.url, *_kv_flags("--header", server.headers, ": ")]]


def _claude_remove(name: str) -> list[list[str]]:
    return [["claude", "mcp", "remove", "--scope", "user", name]]


# `codex mcp add` replaces an existing entry; it has no flag for static headers.  Verified against codex-cli 0.162.0.
def _codex_add(name: str, server: Server) -> list[list[str]] | None:
    if isinstance(server, HttpServer):
        return None
    return [["codex", "mcp", "add", name, *_kv_flags("--env", server.env, "="), "--", server.command, *server.args]]


def _codex_remove(name: str) -> list[list[str]]:
    return [["codex", "mcp", "remove", name]]


# Gemini CLI defaults to *project* scope, so `--scope user` is mandatory.  -e/-H are `nargs: 1` arrays and everything
# after `--` becomes server args.  Read from packages/cli/src/commands/mcp/add.ts (the CLI is not installed here).
# Source: https://github.com/google-gemini/gemini-cli/blob/main/packages/cli/src/commands/mcp/add.ts
def _gemini_add(name: str, server: Server) -> list[list[str]] | None:
    base = ["gemini", "mcp", "add", "--scope", "user"]
    if isinstance(server, StdioServer):
        argv = [*base, *_kv_flags("-e", server.env, "="), name, server.command]
        if server.args:
            argv += ["--", *server.args]
        return [argv]
    return [[*base, "--transport", "http", *_kv_flags("-H", server.headers, ": "), name, server.url]]


def _gemini_remove(name: str) -> list[list[str]]:
    return [["gemini", "mcp", "remove", "--scope", "user", name]]


# `agy mcp add` is add-or-update; flags must precede <name>.  Verified against the installed `agy`.
def _agy_add(name: str, server: Server) -> list[list[str]] | None:
    if isinstance(server, StdioServer):
        return [["agy", "mcp", "add", *_kv_flags("--env", server.env, "="), name, "--", server.command, *server.args]]
    return [["agy", "mcp", "add", *_kv_flags("--header", server.headers, ": "), name, server.url]]


def _agy_remove(name: str) -> list[list[str]]:
    return [["agy", "mcp", "remove", name]]


# `grok mcp add` is add-or-update, user scope is the default.  Verified against the installed `grok`.
def _grok_add(name: str, server: Server) -> list[list[str]] | None:
    base = ["grok", "mcp", "add", "--scope", "user"]
    if isinstance(server, StdioServer):
        return [[*base, name, *_kv_flags("-e", server.env, "="), "--", server.command, *server.args]]
    return [[*base, "--transport", "http", name, server.url, *_kv_flags("--header", server.headers, ": ")]]


def _grok_remove(name: str) -> list[list[str]]:
    return [["grok", "mcp", "remove", "--scope", "user", name]]


# `copilot mcp add` refuses to overwrite.  Verified against GitHub Copilot CLI 1.0.70.
def _copilot_add(name: str, server: Server) -> list[list[str]] | None:
    if isinstance(server, StdioServer):
        return [["copilot", "mcp", "add", *_kv_flags("--env", server.env, "="), name, "--", server.command, *server.args]]
    return [["copilot", "mcp", "add", "--transport", "http", *_kv_flags("--header", server.headers, ": "), name, server.url]]


def _copilot_remove(name: str) -> list[list[str]]:
    return [["copilot", "mcp", "remove", name]]


@dataclass(frozen=True)
class _Cli:
    add: Callable[[str, Server], list[list[str]] | None]
    remove: Callable[[str], list[list[str]]]
    remove_before_add: bool  # the CLI errors on an existing name, so replace = remove + add
    where: str  # what the CLI changes, for the summary


# ---------------------------------------------------------------------------
# Warnings: things the user should know about a particular agent/server combination
# ---------------------------------------------------------------------------


def _is_plain_http_remote(server: Server) -> bool:
    if not isinstance(server, HttpServer) or not server.url.startswith("http://"):
        return False
    return (urlsplit(server.url).hostname or "") not in {"localhost", "127.0.0.1", "::1"}


def _warn_kiro(server: Server) -> list[str]:
    if _is_plain_http_remote(server):
        return ["Kiro only accepts HTTPS (or localhost HTTP) for remote MCP servers; a plain-HTTP LAN URL may be rejected."]
    return []


def _warn_claude_desktop(server: Server) -> list[str]:
    if isinstance(server, HttpServer):
        return ["Claude Desktop cannot load remote servers from its config file; this entry bridges through `npx mcp-remote`, which needs Node.js 18+."]
    return []


# ---------------------------------------------------------------------------
# Locations.  (base, segments): base is "home" or "appdata" (Windows %APPDATA%).
# ---------------------------------------------------------------------------

_Loc = tuple[str, tuple[str, ...]]
_Locations = dict[str, tuple[_Loc, ...]]


def _everywhere(*locs: _Loc) -> _Locations:
    return {"macos": locs, "linux": locs, "windows": locs}


def _per_os(macos: tuple[_Loc, ...], linux: tuple[_Loc, ...], windows: tuple[_Loc, ...]) -> _Locations:
    return {"macos": macos, "linux": linux, "windows": windows}


def _home(*segments: str) -> _Loc:
    return ("home", tuple(segments))


def _appdata(*segments: str) -> _Loc:
    return ("appdata", tuple(segments))


# VS Code's user folder: https://code.visualstudio.com/docs/configure/settings ("Settings file locations").
# The user-profile mcp.json and Cline's legacy globalStorage live inside it.
def _vscode_user(*more: str) -> _Locations:
    return _per_os(
        (_home("Library", "Application Support", "Code", "User", *more),),
        (_home(".config", "Code", "User", *more),),
        (_appdata("Code", "User", *more),),
    )


@dataclass(frozen=True)
class _Detect:
    clis: tuple[str, ...] = ()  # binaries whose presence means "installed"
    apps: tuple[str, ...] = ()  # macOS app bundles
    markers: tuple[str, ...] = ()  # paths relative to home (a "/"-separated string); presence means "installed"
    globs: tuple[str, ...] = ()  # glob patterns relative to home
    bin_dirs: tuple[str, ...] = ()  # extra CLI directories relative to home


@dataclass(frozen=True)
class _Impl:
    spec: AgentSpec
    fmt: Literal["json", "toml"]
    container: tuple[str, ...]  # key path to the map of servers inside the file
    render: Callable[[Server], dict]
    locations: _Locations
    detect: _Detect
    cli: _Cli | None = None
    skeleton: dict = field(default_factory=dict)  # extra top-level keys for a brand-new file
    warn: Callable[[Server], list[str]] | None = None


def _spec(
    id: str,
    name: str,
    docs_url: str,
    notes: str,
    *,
    cli: str | None = None,
    stdio: bool = True,
    http: bool = True,
) -> AgentSpec:
    return AgentSpec(id=id, name=name, supports_stdio=stdio, supports_http=http, docs_url=docs_url, notes=notes, cli=cli)


_IMPL_LIST: list[_Impl] = [
    # --- Claude Code ------------------------------------------------------------------------------------
    # User-scope servers live in the top-level `mcpServers` of ~/.claude.json (all OSes).  With CLAUDE_CONFIG_DIR set
    # the file is $CLAUDE_CONFIG_DIR/.claude.json (verified).  Source: https://code.claude.com/docs/en/mcp
    _Impl(
        spec=_spec(
            "claude-code", "Claude Code", "https://code.claude.com/docs/en/mcp",
            "Restart running Claude Code sessions (or run /mcp) to load it.", cli="claude",
        ),
        fmt="json",
        container=("mcpServers",),
        render=_render_claude_code,
        locations=_everywhere(_home(".claude.json")),
        detect=_Detect(clis=("claude",), markers=(".claude.json", ".claude"), bin_dirs=(".claude/local",)),
        cli=_Cli(_claude_add, _claude_remove, remove_before_add=True, where="user scope"),
    ),
    # --- Claude Desktop ---------------------------------------------------------------------------------
    # macOS ~/Library/Application Support/Claude/claude_desktop_config.json, Windows %APPDATA%\Claude\...
    # (https://modelcontextprotocol.io/docs/develop/connect-local-servers).  The Linux path is Electron's userData
    # convention; Anthropic does not document it.
    _Impl(
        spec=_spec(
            "claude-desktop", "Claude Desktop", "https://modelcontextprotocol.io/docs/develop/connect-local-servers",
            "Quit and reopen Claude Desktop. Remote servers are bridged through `npx mcp-remote` (needs Node.js 18+).",
        ),
        fmt="json",
        container=("mcpServers",),
        render=_render_claude_desktop,
        locations=_per_os(
            (_home("Library", "Application Support", "Claude", "claude_desktop_config.json"),),
            (_home(".config", "Claude", "claude_desktop_config.json"),),
            (_appdata("Claude", "claude_desktop_config.json"),),
        ),
        detect=_Detect(apps=("Claude.app",), markers=("Library/Application Support/Claude",)),
        warn=_warn_claude_desktop,
    ),
    # --- Codex ------------------------------------------------------------------------------------------
    # ~/.codex/config.toml, shared by the Codex CLI, the ChatGPT/Codex desktop app and the IDE extension.
    _Impl(
        spec=_spec(
            "codex", "Codex", "https://learn.chatgpt.com/docs/extend/mcp?surface=cli",
            "Restart Codex (CLI session, desktop app or IDE extension) after adding.", cli="codex",
        ),
        fmt="toml",
        container=("mcp_servers",),
        render=_render_codex,
        locations=_everywhere(_home(".codex", "config.toml")),
        detect=_Detect(clis=("codex",), apps=("Codex.app",), markers=(".codex",)),
        cli=_Cli(_codex_add, _codex_remove, remove_before_add=False, where="~/.codex/config.toml"),
    ),
    # --- Gemini CLI -------------------------------------------------------------------------------------
    _Impl(
        spec=_spec(
            "gemini", "Gemini CLI", "https://geminicli.com/docs/tools/mcp-server/",
            "Restart Gemini CLI (or run /mcp reload) after adding.", cli="gemini",
        ),
        fmt="json",
        container=("mcpServers",),
        render=_render_gemini,
        locations=_everywhere(_home(".gemini", "settings.json")),
        detect=_Detect(clis=("gemini",), markers=(".gemini/settings.json",)),
        cli=_Cli(_gemini_add, _gemini_remove, remove_before_add=False, where="user scope"),
    ),
    # --- Antigravity ------------------------------------------------------------------------------------
    _Impl(
        spec=_spec(
            "antigravity", "Antigravity", "https://antigravity.google/docs/mcp",
            "Reload the MCP list in Antigravity (/mcp in the CLI) or restart it after adding.", cli="agy",
        ),
        fmt="json",
        container=("mcpServers",),
        render=_render_antigravity,
        locations=_everywhere(_home(".gemini", "config", "mcp_config.json")),
        detect=_Detect(clis=("agy", "antigravity"), apps=("Antigravity.app",), markers=(".gemini/config", ".gemini/antigravity")),
        cli=_Cli(_agy_add, _agy_remove, remove_before_add=False, where="~/.gemini/config/mcp_config.json"),
    ),
    # --- Cursor -----------------------------------------------------------------------------------------
    _Impl(
        spec=_spec("cursor", "Cursor", "https://cursor.com/docs/context/mcp", "Restart Cursor (or toggle the server in Settings > MCP) after adding."),
        fmt="json",
        container=("mcpServers",),
        render=_render_cursor,
        locations=_everywhere(_home(".cursor", "mcp.json")),
        detect=_Detect(clis=("cursor", "cursor-agent"), apps=("Cursor.app",), markers=(".cursor",)),
    ),
    # --- VS Code ----------------------------------------------------------------------------------------
    # The user-profile mcp.json ("MCP: Open User Configuration").  The docs now call this destination deprecated in
    # favour of the portable ~/.copilot/mcp-config.json (agent "copilot"), but it is still read.
    _Impl(
        spec=_spec(
            "vscode", "VS Code", "https://code.visualstudio.com/docs/copilot/customization/mcp-servers",
            "Reload the VS Code window; start the server from the MCP view or the chat tools picker.",
        ),
        fmt="json",
        container=("servers",),
        render=_render_vscode,
        locations=_vscode_user("mcp.json"),
        detect=_Detect(clis=("code",), apps=("Visual Studio Code.app",), markers=("Library/Application Support/Code/User",)),
    ),
    # --- Windsurf (renamed Devin Desktop on 2026-06-02; legacy MCP file, still imported) -----------------
    _Impl(
        spec=_spec(
            "windsurf", "Windsurf", "https://docs.devin.ai/desktop/cascade/mcp",
            "Windsurf is now Devin Desktop; this is the legacy Windsurf file. Refresh MCP servers or restart it after adding.",
        ),
        fmt="json",
        container=("mcpServers",),
        render=_render_windsurf,
        locations=_everywhere(_home(".codeium", "windsurf", "mcp_config.json")),
        detect=_Detect(clis=("windsurf", "surf"), apps=("Windsurf.app",), markers=(".codeium/windsurf",), bin_dirs=(".codeium/windsurf/bin",)),
    ),
    # --- Cline ------------------------------------------------------------------------------------------
    # Cline 4.x keeps MCP settings in one shared file for the IDE extensions, CLI and SDK:
    # ~/.cline/data/settings/cline_mcp_settings.json (CLINE_MCP_SETTINGS_PATH / CLINE_DATA_DIR / CLINE_DIR relocate it).
    # Older extensions used VS Code's globalStorage (kept as a secondary candidate).
    # Sources: https://docs.cline.bot/cline-cli/configuration  https://docs.cline.bot/mcp/configuring-mcp-servers
    _Impl(
        spec=_spec("cline", "Cline", "https://docs.cline.bot/mcp/configuring-mcp-servers", "Reload Cline's MCP servers (MCP Servers panel) or restart the editor after adding."),
        fmt="json",
        container=("mcpServers",),
        render=_render_cline,
        locations={
            os_name: (
                _home(".cline", "data", "settings", "cline_mcp_settings.json"),
                *_vscode_user("globalStorage", "saoudrizwan.claude-dev", "settings", "cline_mcp_settings.json")[os_name],
            )
            for os_name in _OS_FAMILIES
        },
        detect=_Detect(
            clis=("cline",),
            markers=(".cline", "Library/Application Support/Code/User/globalStorage/saoudrizwan.claude-dev"),
            globs=(".vscode/extensions/saoudrizwan.claude-dev-*",),
        ),
    ),
    # --- Grok Build -------------------------------------------------------------------------------------
    _Impl(
        spec=_spec("grok", "Grok Build", "https://docs.x.ai/build/features/mcp-servers", "Restart Grok Build (or run `grok mcp doctor`) after adding.", cli="grok"),
        fmt="toml",
        container=("mcp_servers",),
        render=_render_grok,
        locations=_everywhere(_home(".grok", "config.toml")),
        detect=_Detect(clis=("grok",), markers=(".grok",), bin_dirs=(".grok/bin",)),
        cli=_Cli(_grok_add, _grok_remove, remove_before_add=False, where="user scope"),
    ),
    # --- Devin (CLI and Devin Desktop's Devin Local agent) -----------------------------------------------
    _Impl(
        spec=_spec(
            "devin", "Devin", "https://docs.devin.ai/cli/extensibility/mcp/configuration",
            "Applies to the Devin CLI and Devin Desktop (formerly Windsurf). Restart it after adding.",
        ),
        fmt="json",
        container=("mcpServers",),
        render=_render_devin,
        locations=_per_os(
            (_home(".config", "devin", "mcp_config.json"),),
            (_home(".config", "devin", "mcp_config.json"),),
            (_appdata("devin", "mcp_config.json"),),
        ),
        detect=_Detect(clis=("devin", "devin-desktop"), apps=("Devin.app",), markers=(".config/devin",)),
    ),
    # --- OpenCode ---------------------------------------------------------------------------------------
    # ~/.config/opencode/opencode.json (or .jsonc, both are read); xdg-basedir puts it under ~/.config on Windows too.
    _Impl(
        spec=_spec("opencode", "OpenCode", "https://opencode.ai/docs/mcp-servers/", "Restart OpenCode after adding."),
        fmt="json",
        container=("mcp",),
        render=_render_opencode,
        locations=_everywhere(_home(".config", "opencode", "opencode.json"), _home(".config", "opencode", "opencode.jsonc")),
        detect=_Detect(clis=("opencode",), markers=(".config/opencode",), bin_dirs=(".opencode/bin",)),
        skeleton={"$schema": "https://opencode.ai/config.json"},
    ),
    # --- Kiro -------------------------------------------------------------------------------------------
    _Impl(
        spec=_spec("kiro", "Kiro", "https://kiro.dev/docs/mcp/configuration/", "Kiro reloads MCP config automatically; restart it if the server does not appear."),
        fmt="json",
        container=("mcpServers",),
        render=_render_kiro,
        locations=_everywhere(_home(".kiro", "settings", "mcp.json")),
        detect=_Detect(clis=("kiro-cli", "kiro"), apps=("Kiro.app",), markers=(".kiro",)),
        warn=_warn_kiro,
    ),
    # --- Zed --------------------------------------------------------------------------------------------
    # settings.json is JSON-with-comments; `context_servers`.  Paths: ~/.config/zed/settings.json on macOS and Linux
    # (https://zed.dev/docs/configuring-zed); %APPDATA%\Zed\settings.json on Windows (from Zed's source, not in the docs).
    _Impl(
        spec=_spec("zed", "Zed", "https://zed.dev/docs/ai/mcp", "Zed picks the change up immediately; check Agent Panel > Settings."),
        fmt="json",
        container=("context_servers",),
        render=_render_zed,
        locations=_per_os(
            (_home(".config", "zed", "settings.json"),),
            (_home(".config", "zed", "settings.json"),),
            (_appdata("Zed", "settings.json"),),
        ),
        detect=_Detect(clis=("zed",), apps=("Zed.app",), markers=(".config/zed",)),
    ),
    # --- GitHub Copilot CLI / portable user file ----------------------------------------------------------
    _Impl(
        spec=_spec(
            "copilot", "GitHub Copilot CLI", "https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers",
            "Restart Copilot CLI (or VS Code's Agent Host, which reads the same file) after adding.", cli="copilot",
        ),
        fmt="json",
        container=("mcpServers",),
        render=_render_copilot,
        locations=_everywhere(_home(".copilot", "mcp-config.json")),
        detect=_Detect(clis=("copilot",), markers=(".copilot",)),
        cli=_Cli(_copilot_add, _copilot_remove, remove_before_add=True, where="~/.copilot/mcp-config.json"),
    ),
]

_IMPLS: dict[str, _Impl] = {impl.spec.id: impl for impl in _IMPL_LIST}
AGENTS: dict[str, AgentSpec] = {agent_id: impl.spec for agent_id, impl in _IMPLS.items()}


def _impl(agent: str) -> _Impl:
    try:
        return _IMPLS[agent]
    except KeyError:
        raise ValueError(f"unknown agent {agent!r}; known agents: {', '.join(_IMPLS)}") from None


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def _join(os_family: str, root: str, *segments: str) -> str:
    if os_family == "windows":
        return ntpath.join(root.replace("/", "\\"), *segments)
    return posixpath.join(root, *segments)


def _locations(impl: _Impl, os_family: str, home: str, appdata: str | None) -> list[str]:
    if os_family not in _OS_FAMILIES:
        raise ValueError(f"unknown os_family {os_family!r}; expected one of {_OS_FAMILIES}")
    if os_family == "windows" and appdata is None:
        appdata = _join("windows", home, "AppData", "Roaming")
    paths: list[str] = []
    for base, segments in impl.locations.get(os_family, ()):
        root = home if base == "home" else appdata
        if root is None:  # an %APPDATA% location on macOS/Linux; cannot happen with the table above
            continue
        paths.append(_join(os_family, root, *segments))
    return paths


def config_path(agent: str, os_family: OsFamily, home: str, *, appdata: str | None = None) -> str | None:
    """Where ``agent`` keeps its MCP servers on that OS, or ``None`` if it does not exist there.

    Windows paths use backslashes; ``appdata`` (``%APPDATA%``) defaults to ``home + \\AppData\\Roaming``.
    This is the *primary* location; see :func:`config_path_candidates` for others a guest might use.
    """

    paths = _locations(_impl(agent), os_family, home, appdata)
    return paths[0] if paths else None


def config_path_candidates(agent: str, os_family: OsFamily, home: str, *, appdata: str | None = None) -> list[str]:
    """Every known location of the config file, primary first (e.g. OpenCode's ``.json`` and ``.jsonc``,
    Cline's shared file and its legacy VS Code globalStorage file).  Probe these in a guest to pick the one
    that already exists, then pass its text as ``existing_text`` and use that path for the edit."""

    return _locations(_impl(agent), os_family, home, appdata)


def render_entry(agent: str, server: Server) -> dict:
    """The agent-specific dict for one server (what goes under the server's name in the config file).

    Entries are rendered fresh each call, so callers may mutate the result.
    """

    impl = _impl(agent)
    _validate_server(server)
    _require(_supports(impl, server), f"{impl.spec.name} does not support {_kind(server)} servers")
    return impl.render(server)


def _supports(impl: _Impl, server: Server) -> bool:
    return impl.spec.supports_stdio if isinstance(server, StdioServer) else impl.spec.supports_http


def _kind(server: Server) -> str:
    return "stdio" if isinstance(server, StdioServer) else "HTTP"


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------


def _detect_newline(text: str) -> str:
    crlf = text.count("\r\n")
    return "\r\n" if crlf and crlf * 2 >= text.count("\n") else "\n"


def _line_start(text: str, pos: int) -> int:
    return text.rfind("\n", 0, pos) + 1


def _line_indent(text: str, pos: int) -> str:
    start = _line_start(text, pos)
    end = start
    while end < len(text) and text[end] in " \t":
        end += 1
    return text[start:end]


def _first_on_line(text: str, pos: int) -> bool:
    return text[_line_start(text, pos) : pos].strip(" \t") == ""


_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


def _starts_its_line(text: str, pos: int) -> bool:
    """Like ``_first_on_line`` but ``/* ... */`` comments in front of ``pos`` do not count as content."""

    return _BLOCK_COMMENT_RE.sub("", text[_line_start(text, pos) : pos]).strip(" \t") == ""


def _where(text: str, pos: int) -> str:
    line = text.count("\n", 0, pos) + 1
    return f"line {line}, column {pos - (text.rfind(chr(10), 0, pos) + 1) + 1}"


# ---------------------------------------------------------------------------
# JSON / JSONC: surgical editing that leaves every untouched byte alone
# ---------------------------------------------------------------------------

_STRING = r'"[^"\\]*(?:\\.[^"\\]*)*"'
_TOKEN_RE = re.compile(
    rf"(?P<ws>[ \t\r\n]+)|(?P<lc>//[^\r\n]*)|(?P<bc>/\*.*?\*/)|(?P<str>{_STRING})|(?P<p>[{{}}\[\]:,])|(?P<lit>[^\s{{}}\[\]:,\"/]+)",
    re.DOTALL,
)
_STRING_OR_COMMENT_RE = re.compile(rf"{_STRING}|//[^\r\n]*|/\*.*?\*/", re.DOTALL)
_TRAILING_COMMA_RE = re.compile(rf"({_STRING})|,(?=\s*[}}\]])", re.DOTALL)
_INDENT_RE = re.compile(r'^([ \t]+)(?=["{}\[\]])', re.MULTILINE)  # first indented line that holds JSON, not a comment


def _strip_jsonc(text: str) -> str:
    """Comments and trailing commas removed; everything else untouched (string-aware)."""

    def drop_comment(match: re.Match) -> str:
        token = match.group()
        if token[0] == '"':
            return token
        return " " if token[1] == "*" else ""

    def drop_comma(match: re.Match) -> str:
        return match.group(1) or ""

    return _TRAILING_COMMA_RE.sub(drop_comma, _STRING_OR_COMMENT_RE.sub(drop_comment, text))


def _loads_jsonc(text: str) -> Any:
    try:
        return json.loads(_strip_jsonc(text))
    except ValueError as exc:  # JSONDecodeError
        raise ConfigError(f"existing config is not valid JSON: {exc}") from None


def _tokenize(text: str) -> list[tuple[str, int, int]]:
    """Significant tokens as ``(kind, start, end)``; kind is the punctuation itself, ``"`` for a string, ``0`` for a literal."""

    tokens: list[tuple[str, int, int]] = []
    pos = 0
    for match in _TOKEN_RE.finditer(text):
        if match.start() != pos:
            raise ConfigError(f"existing config is not valid JSON: unexpected character at {_where(text, pos)}")
        pos = match.end()
        kind = match.lastgroup
        if kind in ("ws", "lc", "bc"):
            continue
        if kind == "p":
            tokens.append((match.group(), match.start(), pos))
        elif kind == "str":
            tokens.append(('"', match.start(), pos))
        else:
            tokens.append(("0", match.start(), pos))
    if pos != len(text):
        raise ConfigError(f"existing config is not valid JSON: unexpected character at {_where(text, pos)}")
    return tokens


class _Member:
    __slots__ = ("key", "key_start", "val_kind", "val_tok", "val_start", "val_end", "comma")

    def __init__(self, key: str, key_start: int, val_kind: str, val_tok: int, val_start: int, val_end: int, comma: int | None) -> None:
        self.key = key
        self.key_start = key_start
        self.val_kind = val_kind
        self.val_tok = val_tok
        self.val_start = val_start
        self.val_end = val_end
        self.comma = comma  # offset of the comma after this member, if any


class _Obj:
    __slots__ = ("open", "close", "members")

    def __init__(self, open_pos: int, close_pos: int, members: list[_Member]) -> None:
        self.open = open_pos
        self.close = close_pos
        self.members = members


def _skip_value(tokens: list[tuple[str, int, int]], i: int) -> int:
    kind = tokens[i][0]
    if kind in "{[":
        depth = 0
        while i < len(tokens):
            k = tokens[i][0]
            if k in "{[":
                depth += 1
            elif k in "}]":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        raise ConfigError("existing config is not valid JSON: unterminated object or array")
    if kind in '"0':
        return i + 1
    raise ConfigError("existing config is not valid JSON: unexpected token")


def _parse_object(text: str, tokens: list[tuple[str, int, int]], i: int) -> _Obj:
    """Members of the object whose ``{`` is token ``i``; values are skipped, not parsed."""

    if i >= len(tokens) or tokens[i][0] != "{":
        raise ConfigError("existing config is not valid JSON: expected an object")
    open_pos = tokens[i][1]
    members: list[_Member] = []
    j = i + 1
    n = len(tokens)
    while True:
        if j >= n:
            raise ConfigError("existing config is not valid JSON: unterminated object")
        kind, start, end = tokens[j]
        if kind == "}":
            return _Obj(open_pos, start, members)
        if kind != '"' or j + 2 >= n or tokens[j + 1][0] != ":":
            raise ConfigError(f"existing config is not valid JSON: expected a key at {_where(text, start)}")
        key = json.loads(text[start:end])
        j += 2
        val_kind, val_start, _ = tokens[j]
        val_tok = j
        j = _skip_value(tokens, j)
        val_end = tokens[j - 1][2]
        comma = None
        if j < n and tokens[j][0] == ",":
            comma = tokens[j][1]
            j += 1
        members.append(_Member(key, start, val_kind, val_tok, val_start, val_end, comma))


def _find_member(obj: _Obj, key: str) -> int | None:
    for index in range(len(obj.members) - 1, -1, -1):  # JSON.parse semantics: the last duplicate wins
        if obj.members[index].key == key:
            return index
    return None


def _detect_indent(text: str) -> str:
    match = _INDENT_RE.search(text)
    if not match:
        return "  "
    whitespace = match.group(1)
    return "\t" if whitespace[0] == "\t" else " " * len(whitespace)


def _dumps(value: Any, unit: str) -> str:
    return json.dumps(value, indent=unit, ensure_ascii=False)


def _render_member(key: str, value: Any, indent: str, unit: str, nl: str) -> str:
    body = _dumps(value, unit).replace("\n", nl + indent)
    return f"{json.dumps(key, ensure_ascii=False)}: {body}"


def _skip_same_line_comment(text: str, pos: int) -> int:
    """Offset just after a comment that trails ``pos`` on the same line (or ``pos`` if there is none)."""

    n = len(text)
    j = pos
    while j < n and text[j] in " \t":
        j += 1
    if text.startswith("//", j):
        while j < n and text[j] not in "\r\n":
            j += 1
        return j
    if text.startswith("/*", j):
        end = text.find("*/", j + 2)
        if end != -1 and "\n" not in text[j:end]:
            k = end + 2
            while k < n and text[k] in " \t":
                k += 1
            if k >= n or text[k] in "\r\n":
                return end + 2
    return pos


def _edits_insert(text: str, obj: _Obj, key: str, value: Any, unit: str, nl: str) -> list[tuple[int, int, str]]:
    members = obj.members
    if not members:
        base = _line_indent(text, obj.open)
        indent = base + unit
        member = _render_member(key, value, indent, unit, nl)
        if text[obj.open + 1 : obj.close].strip() == "":
            return [(obj.open, obj.close + 1, "{" + nl + indent + member + nl + base + "}")]
        return [(obj.open + 1, obj.open + 1, nl + indent + member)]  # comments inside: keep them
    last = members[-1]
    trailing = last.comma is not None
    if _starts_its_line(text, last.key_start):
        indent = _line_indent(text, last.key_start)
        member = _render_member(key, value, indent, unit, nl)
        after = last.comma + 1 if trailing else last.val_end
        eol = _skip_same_line_comment(text, after)
        addition = nl + indent + member + ("," if trailing else "")
        if trailing:
            return [(eol, eol, addition)]
        if eol == last.val_end:
            return [(eol, eol, "," + addition)]
        return [(last.val_end, last.val_end, ","), (eol, eol, addition)]
    member = f"{json.dumps(key, ensure_ascii=False)}: {json.dumps(value, ensure_ascii=False)}"  # one-line object
    if trailing:
        return [(last.comma + 1, last.comma + 1, " " + member + ",")]
    return [(last.val_end, last.val_end, ", " + member)]


def _edit_replace(text: str, member: _Member, value: Any, unit: str, nl: str) -> tuple[int, int, str]:
    if _starts_its_line(text, member.key_start):
        indent = _line_indent(text, member.key_start)
        new = _dumps(value, unit).replace("\n", nl + indent)
    else:
        new = json.dumps(value, ensure_ascii=False)
    return (member.val_start, member.val_end, new)


def _edits_remove(text: str, obj: _Obj, index: int) -> list[tuple[int, int, str]]:
    members = obj.members
    member = members[index]
    n = len(text)
    after = member.comma + 1 if member.comma is not None else member.val_end
    if len(members) == 1 and text[obj.open + 1 : member.key_start].strip() == "" and text[after : obj.close].strip() == "":
        return [(obj.open, obj.close + 1, "{}")]
    eol = _skip_same_line_comment(text, after)
    j = eol
    while j < n and text[j] in " \t":
        j += 1
    if _first_on_line(text, member.key_start) and (j >= n or text[j] in "\r\n"):
        start = _line_start(text, member.key_start)
        end = j
        if j < n:
            end = j + 2 if text.startswith("\r\n", j) else j + 1
    else:  # shares its line with other members
        start = member.key_start
        end = after
        while end < n and text[end] in " \t":
            end += 1
    edits = [(start, end, "")]
    if member.comma is None and index > 0:  # last member without a trailing comma: the previous comma must go
        previous = members[index - 1]
        if previous.comma is not None:
            if start == member.key_start and text[previous.comma + 1 : member.key_start].strip(" \t") == "":
                return [(previous.comma, end, "")]  # `{"a": 1, "b": 2}` -> `{"a": 1}`
            edits.append((previous.comma, previous.comma + 1, ""))
    return edits


def _apply_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
    ordered = sorted(edits, key=lambda e: (e[0], e[1]), reverse=True)
    for (start, end, _), (next_start, next_end, _) in zip(ordered, ordered[1:]):
        if next_end > start:
            raise ConfigError("internal error: overlapping edits")
    for start, end, replacement in ordered:
        text = text[:start] + replacement + text[end:]
    return text


def _same(a: Any, b: Any) -> bool:
    """``a == b`` for parsed config data, but NaN equals NaN (TOML has ``nan``; Python's json accepts ``NaN``)."""

    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(v, b[k]) for k, v in a.items())
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, float) and isinstance(b, float) and a != a and b != b:
        return True
    if isinstance(a, bool) or isinstance(b, bool):  # True must not equal 1
        return type(a) is type(b) and a == b
    return a == b


def _nested(path: Sequence[str], leaf: Any) -> dict:
    node = leaf
    for key in reversed(path):
        node = {key: node}
    return node


def _navigate(data: Any, path: Sequence[str]) -> Any:
    for key in path:
        if not isinstance(data, dict) or key not in data:
            return None
        data = data[key]
    return data


def _surgical_json(text: str, path: tuple[str, ...], name: str, entry: dict | None) -> str:
    tokens = _tokenize(text)
    unit = _detect_indent(text)
    nl = _detect_newline(text)
    objs = [_parse_object(text, tokens, 0)]
    for key in path:
        index = _find_member(objs[-1], key)
        if index is None:
            break
        member = objs[-1].members[index]
        if member.val_kind != "{":
            raise ConfigError(f"existing config has a non-object value at {'.'.join(path[: len(objs)])}")
        objs.append(_parse_object(text, tokens, member.val_tok))
    found = len(objs) - 1
    if found == len(path):
        container = objs[-1]
        index = _find_member(container, name)
        if entry is None:
            return text if index is None else _apply_edits(text, _edits_remove(text, container, index))
        if index is not None:
            return _apply_edits(text, [_edit_replace(text, container.members[index], entry, unit, nl)])
        return _apply_edits(text, _edits_insert(text, container, name, entry, unit, nl))
    if entry is None:  # the whole container is missing: nothing to remove
        return text
    missing = path[found:]
    value = _nested(missing[1:], {name: entry})
    return _apply_edits(text, _edits_insert(text, objs[-1], missing[0], value, unit, nl))


def _json_document(path: tuple[str, ...], name: str, entry: dict | None, skeleton: dict) -> str:
    leaf: dict = {} if entry is None else {name: entry}
    return json.dumps({**skeleton, **_nested(path, leaf)}, indent=2, ensure_ascii=False) + "\n"


def _expected_json(original: dict, path: tuple[str, ...], name: str, entry: dict | None) -> dict:
    """What ``original`` should parse to after the edit, computed on plain Python objects."""

    expected = copy.deepcopy(original)
    node = expected
    for key in path:
        if entry is None:
            node = node.get(key) if isinstance(node, dict) else None
            if node is None:
                return expected
        else:
            node = node.setdefault(key, {})
    if entry is None:
        node.pop(name, None)
    else:
        node[name] = entry
    return expected


def _merge_json(impl: _Impl, existing_text: str | None, name: str, server: Server | None) -> str:
    path = impl.container
    entry = impl.render(server) if server is not None else None
    if existing_text is None or existing_text.strip() == "":
        return _json_document(path, name, entry, impl.skeleton if entry is not None else {})
    bom = "\ufeff" if existing_text.startswith("\ufeff") else ""
    body = existing_text[len(bom) :]
    # Only comments/whitespace is a valid "empty" file for JSONC tools; everything else must be an object.
    stripped = _strip_jsonc(body)
    if stripped.strip() == "":
        return existing_text.rstrip() + "\n" + _json_document(path, name, entry, impl.skeleton if entry is not None else {})
    original = _loads_jsonc(body)
    if not isinstance(original, dict):
        raise ConfigError("existing config is not a JSON object")
    container = _navigate(original, path)
    if container is not None and not isinstance(container, dict):
        raise ConfigError(f"existing config has a non-object value at {'.'.join(path)}")
    present = isinstance(container, dict) and name in container
    if entry is None and not present:
        return existing_text
    if entry is not None and present and _same(container[name], entry):
        return existing_text  # already exactly this: leave the file alone
    expected = _expected_json(original, path, name, entry)
    try:
        json.loads(body)
        strict = True
    except ValueError:
        strict = False
    if strict and "\n" not in body.strip():  # a one-line file has no layout worth preserving
        return bom + json.dumps(expected, indent=2, ensure_ascii=False) + "\n"
    new_body = _surgical_json(body, path, name, entry)
    try:
        ok = _same(_loads_jsonc(new_body), expected)
    except ConfigError:
        ok = False
    if not ok:
        if strict:  # our edit went wrong somehow; plain JSON can always be re-serialised
            return bom + json.dumps(expected, indent=_detect_indent(body), ensure_ascii=False) + "\n"
        raise ConfigError("could not edit the existing config without risking its contents; please edit it by hand")
    return bom + new_body


def _has_entry_json(impl: _Impl, text: str, name: str) -> bool:
    body = text[1:] if text.startswith("\ufeff") else text
    if _strip_jsonc(body).strip() == "":
        return False
    data = _loads_jsonc(body)
    container = _navigate(data, impl.container) if isinstance(data, dict) else None
    return isinstance(container, dict) and name in container


# ---------------------------------------------------------------------------
# TOML: replace/remove exactly one [mcp_servers.<name>] table (and sub-tables), leave other bytes alone
# ---------------------------------------------------------------------------

_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_BARE_PART_RE = re.compile(r"[^\s=.\[\]\"'#]+")
_TOML_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\", "e": "\x1b"}


def _toml_quote(value: str) -> str:
    out = ['"']
    for ch in value:
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\f":
            out.append("\\f")
        elif ord(ch) < 0x20 or ch == "\x7f":
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _toml_key_text(key: str) -> str:
    return key if _BARE_KEY_RE.match(key) else _toml_quote(key)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return _toml_quote(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise TypeError(f"cannot write {type(value).__name__} as TOML")


def _toml_block(path: Sequence[str], entry: dict, nl: str) -> str:
    """``[path]`` with the scalar/array keys, then one sub-table per dict value (like the agents' own writers)."""

    lines = ["[" + ".".join(_toml_key_text(p) for p in path) + "]"]
    tables: list[tuple[str, dict]] = []
    for key, value in entry.items():
        if isinstance(value, dict):
            if value:
                tables.append((key, value))
        else:
            lines.append(f"{_toml_key_text(key)} = {_toml_value(value)}")
    text = nl.join(lines) + nl
    for key, value in tables:
        text += nl + _toml_block([*path, key], value, nl)
    return text


class _THeader:
    __slots__ = ("start", "parts", "array")

    def __init__(self, start: int, parts: list[str], array: bool) -> None:
        self.start = start  # offset of the start of the header's line
        self.parts = parts
        self.array = array


def _toml_error(text: str, pos: int, what: str) -> ConfigError:
    return ConfigError(f"existing TOML config could not be read ({what} at {_where(text, pos)})")


def _toml_basic_string(text: str, k: int) -> tuple[str, int]:
    """Decode the ``"..."`` string at ``k``; returns (value, index after the closing quote)."""

    out: list[str] = []
    i = k + 1
    n = len(text)
    while i < n:
        c = text[i]
        if c == '"':
            return "".join(out), i + 1
        if c in "\r\n":
            break
        if c == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt in _TOML_ESCAPES:
                out.append(_TOML_ESCAPES[nxt])
                i += 2
                continue
            width = {"u": 4, "U": 8, "x": 2}.get(nxt)
            if width and re.fullmatch(r"[0-9A-Fa-f]+", text[i + 2 : i + 2 + width] or "-"):
                try:
                    out.append(chr(int(text[i + 2 : i + 2 + width], 16)))
                except (ValueError, OverflowError):
                    out.append("\ufffd")
                i += 2 + width
                continue
        out.append(c)
        i += 1
    raise _toml_error(text, k, "unterminated string")


def _toml_literal_string(text: str, k: int) -> tuple[str, int]:
    end = text.find("'", k + 1)
    if end == -1 or any(c in text[k + 1 : end] for c in "\r\n"):
        raise _toml_error(text, k, "unterminated string")
    return text[k + 1 : end], end + 1


def _toml_skip_multiline(text: str, k: int, quote: str) -> int:
    """``k`` is just after the opening ``\"\"\"``/``'''``; returns the index after the closing delimiter."""

    delim = quote * 3
    i = k
    n = len(text)
    while i < n:
        if quote == '"' and text[i] == "\\":
            i += 2
            continue
        if text.startswith(delim, i):
            i += 3
            extra = 0
            while extra < 2 and i < n and text[i] == quote:  # up to two quotes may directly precede the closer
                i += 1
                extra += 1
            return i
        i += 1
    raise _toml_error(text, k, "unterminated multi-line string")


def _toml_key(text: str, k: int) -> tuple[list[str], int]:
    parts: list[str] = []
    n = len(text)
    while True:
        while k < n and text[k] in " \t":
            k += 1
        if k >= n:
            raise _toml_error(text, k, "unexpected end of file in a key")
        c = text[k]
        if c == '"':
            part, k = _toml_basic_string(text, k)
        elif c == "'":
            part, k = _toml_literal_string(text, k)
        else:
            match = _BARE_PART_RE.match(text, k)
            if not match:
                raise _toml_error(text, k, "unexpected character")
            part, k = match.group(), match.end()
        parts.append(part)
        while k < n and text[k] in " \t":
            k += 1
        if k < n and text[k] == ".":
            k += 1
            continue
        return parts, k


def _toml_skip_value(text: str, k: int) -> int:
    n = len(text)
    while k < n and text[k] in " \t":
        k += 1
    if k >= n:
        return k
    c = text[k]
    if text.startswith('"""', k):
        return _toml_skip_multiline(text, k + 3, '"')
    if text.startswith("'''", k):
        return _toml_skip_multiline(text, k + 3, "'")
    if c == '"':
        return _toml_basic_string(text, k)[1]
    if c == "'":
        return _toml_literal_string(text, k)[1]
    if c in "[{":
        depth = 0
        while k < n:
            c = text[k]
            if c in "[{":
                depth += 1
                k += 1
            elif c in "]}":
                depth -= 1
                k += 1
                if depth == 0:
                    return k
            elif text.startswith('"""', k):
                k = _toml_skip_multiline(text, k + 3, '"')
            elif text.startswith("'''", k):
                k = _toml_skip_multiline(text, k + 3, "'")
            elif c == '"':
                k = _toml_basic_string(text, k)[1]
            elif c == "'":
                k = _toml_literal_string(text, k)[1]
            elif c == "#":
                while k < n and text[k] not in "\r\n":
                    k += 1
            else:
                k += 1
        raise _toml_error(text, k, "unterminated array or inline table")
    while k < n and text[k] not in ",]}#\r\n":  # number, bool, date-time (may contain a space)
        k += 1
    return k


def _toml_next_line(text: str, k: int) -> int:
    n = len(text)
    while k < n and text[k] not in "\r\n":
        k += 1
    if text.startswith("\r\n", k):
        return k + 2
    return min(k + 1, n)


def _toml_scan(text: str) -> tuple[list[_THeader], list[tuple[list[str], list[str]]]]:
    """Table headers (with the offset of their line) and, for every ``key = value`` line, (table, key parts)."""

    headers: list[_THeader] = []
    keys: list[tuple[list[str], list[str]]] = []
    table: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        line_start = i
        j = i
        while j < n and text[j] in " \t":
            j += 1
        if j >= n:
            break
        c = text[j]
        if c in "\r\n" or c == "#":
            i = _toml_next_line(text, j)
            continue
        if c == "[":
            array = text.startswith("[[", j)
            parts, k = _toml_key(text, j + (2 if array else 1))
            closer = "]]" if array else "]"
            if not text.startswith(closer, k):
                raise _toml_error(text, k, "malformed table header")
            headers.append(_THeader(line_start, parts, array))
            table = parts
            i = _toml_next_line(text, k + len(closer))
            continue
        parts, k = _toml_key(text, j)
        if k >= n or text[k] != "=":
            raise _toml_error(text, k, "expected '='")
        keys.append((table, parts))
        i = _toml_next_line(text, _toml_skip_value(text, k + 1))
    return headers, keys


def _toml_sections(text: str, table: str, name: str) -> list[tuple[int, int]]:
    """Spans of ``[table.name]`` and its sub-tables; raises if the server is defined in a way we cannot edit."""

    headers, keys = _toml_scan(text)
    target = [table, name]
    for tparts, kparts in keys:
        full = tparts + kparts
        if full[:1] == [table] and len(full) == 1:
            raise ConfigError(f"existing TOML config defines '{table}' as an inline value; edit it by hand")
        if full[:2] == target and tparts[:2] != target:
            raise ConfigError(f"existing TOML config defines '{name}' with dotted keys or an inline table; edit it by hand")
    spans: list[tuple[int, int]] = []
    for index, header in enumerate(headers):
        if header.parts[:2] != target:
            continue
        if header.array and header.parts == target:
            raise ConfigError(f"existing TOML config defines '{name}' as an array of tables; edit it by hand")
        raw_end = headers[index + 1].start if index + 1 < len(headers) else len(text)
        end = raw_end
        while end > header.start:  # blank/comment lines after the last key belong to whatever follows
            previous_newline = text.rfind("\n", header.start, end - 1)
            line_start = previous_newline + 1 if previous_newline != -1 else header.start
            stripped = text[line_start:end].strip()
            if line_start > header.start and (stripped == "" or stripped.startswith("#")):
                end = line_start
            else:
                break
        if spans and text[spans[-1][1] : header.start].strip() == "":  # only blank lines between: one region
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((header.start, end))
    return spans


def _ends_with_blank_line(text: str) -> bool:
    return re.search(r"\n[ \t]*\r?\n\Z", text) is not None


def _toml_delete(text: str, start: int, end: int) -> str:
    prefix, suffix = text[:start], text[end:]
    if re.match(r"[ \t]*\r?\n", suffix) or suffix == "":
        if _ends_with_blank_line(prefix):  # do not leave a double gap behind
            prefix = re.sub(r"[ \t]*\r?\n\Z", "", prefix)
    if prefix == "":
        suffix = re.sub(r"\A(?:[ \t]*\r?\n)+", "", suffix)
    return prefix + suffix


def _toml_append(text: str, block: str, nl: str) -> str:
    if text.strip() == "":
        return block
    base = text if text.endswith("\n") else text + nl
    if not _ends_with_blank_line(base):
        base += nl
    return base + block


def _toml_normalise(data: dict, table: str) -> dict:
    data = copy.deepcopy(data)
    if isinstance(data.get(table), dict) and not data[table]:
        del data[table]
    return data


def _toml_check(old: str, new: str, table: str, name: str, entry: dict | None) -> None:
    """On Python 3.11+ prove with ``tomllib`` that ``new`` is valid and differs from ``old`` only by our table."""

    if _tomllib is None:
        return
    try:
        old_data = _tomllib.loads(old) if old.strip() else {}
    except _tomllib.TOMLDecodeError:
        return  # an input tomllib rejects (e.g. newer TOML features) cannot be compared
    try:
        new_data = _tomllib.loads(new)
    except _tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"refusing to write invalid TOML: {exc}") from None
    expected = copy.deepcopy(old_data)
    servers = expected.setdefault(table, {})
    if not isinstance(servers, dict):
        raise ConfigError(f"existing TOML config has a non-table '{table}'")
    if entry is None:
        servers.pop(name, None)
    else:
        servers[name] = entry
    if not _same(_toml_normalise(new_data, table), _toml_normalise(expected, table)):
        raise ConfigError("could not edit the existing TOML config without risking its contents; please edit it by hand")


def _merge_toml(impl: _Impl, existing_text: str | None, name: str, server: Server | None) -> str:
    table = impl.container[0]
    text = existing_text or ""
    nl = _detect_newline(text)
    entry = impl.render(server) if server is not None else None
    spans = _toml_sections(text, table, name) if text.strip() else []
    if entry is None:
        if not spans:
            return text
        new = text
        for start, end in reversed(spans):
            new = _toml_delete(new, start, end)
    else:
        block = _toml_block([table, name], entry, nl)
        if not spans:
            new = _toml_append(text, block, nl)
        else:
            (first_start, first_end), rest = spans[0], spans[1:]
            new = text
            for start, end in reversed(rest):  # later spans lie after the first one: its offsets stay valid
                new = _toml_delete(new, start, end)
            new = new[:first_start] + block + new[first_end:]
    _toml_check(text, new, table, name, entry)
    return new


def _has_entry_toml(impl: _Impl, text: str, name: str) -> bool:
    if not text.strip():
        return False
    target = [impl.container[0], name]
    headers, keys = _toml_scan(text)
    # also layouts we refuse to edit (dotted keys, inline tables): the server is there, so removing it must not look like a no-op
    return any(h.parts[:2] == target for h in headers) or any((t + k)[:2] == target for t, k in keys)


# ---------------------------------------------------------------------------
# merge_config
# ---------------------------------------------------------------------------


def merge_config(agent: str, existing_text: str | None, server_name: str, server: Server | None) -> str:
    """Return the config file text with ``server_name`` set to ``server`` (``None`` removes the entry).

    Everything else in ``existing_text`` is preserved byte for byte (comments, key order, indentation, line
    endings, other servers, unrelated settings).  JSON files may contain comments and trailing commas (JSONC); TOML
    changes touch only the ``[mcp_servers.<name>]`` table and its sub-tables.  A missing/blank ``existing_text``
    produces a fresh file.  Raises :class:`ConfigError` when the existing text cannot be edited safely.
    """

    impl = _impl(agent)
    _require(isinstance(server_name, str) and bool(server_name), "server_name must not be empty")
    if server is not None:
        _validate_server(server)
        _require(_supports(impl, server), f"{impl.spec.name} does not support {_kind(server)} servers")
    if impl.fmt == "toml":
        return _merge_toml(impl, existing_text, server_name, server)
    return _merge_json(impl, existing_text, server_name, server)


def _has_entry(impl: _Impl, text: str | None, name: str) -> bool:
    if text is None:
        return False
    return _has_entry_toml(impl, text, name) if impl.fmt == "toml" else _has_entry_json(impl, text, name)


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


def _summary_connect(impl: _Impl, name: str, via_cli: bool, path: str | None, unchanged: bool) -> str:
    spec = impl.spec
    if unchanged:
        return f"{spec.name} already has MCP server '{name}' configured; nothing to change"
    if via_cli and impl.cli is not None:
        binary = spec.cli
        return f"Add MCP server '{name}' to {spec.name} with `{binary} mcp add` ({impl.cli.where})"
    return f"Add MCP server '{name}' to {spec.name} by updating {path}"


def _plan_connect(
    impl: _Impl,
    server_name: str,
    server: Server,
    *,
    path: str | None,
    existing_text: str | None,
    use_cli: bool,
) -> ConnectPlan:
    _validate_name(server_name)
    _validate_server(server)
    spec = impl.spec
    _require(_supports(impl, server), f"{spec.name} does not support {_kind(server)} servers")
    warnings = list(impl.warn(server)) if impl.warn else []

    commands: list[Command] = []
    if use_cli and impl.cli is not None:
        add = impl.cli.add(server_name, server)
        if add is not None:
            present = False
            if impl.cli.remove_before_add:
                try:
                    present = _has_entry(impl, existing_text, server_name)
                except ConfigError as exc:
                    warnings.append(f"could not read the existing config ({exc}); assuming the server is not configured")
            if present:
                commands += [Command(argv) for argv in impl.cli.remove(server_name)]
            commands += [Command(argv) for argv in add]

    edits: list[FileEdit] = []
    unchanged = False
    if path is not None:
        try:
            merged = merge_config(spec.id, existing_text, server_name, server)
        except ConfigError as exc:
            if not commands:
                raise
            warnings.append(f"file fallback unavailable: {exc}")
        else:
            unchanged = existing_text is not None and merged == existing_text
            if not unchanged:
                edits.append(FileEdit(path, merged))
    elif not commands:
        raise ValueError(f"{spec.name} has no MCP config file on this OS")

    if unchanged:  # the file already holds exactly this entry: nothing to run, nothing to write
        return ConnectPlan(spec.id, server_name, [], [], _summary_connect(impl, server_name, False, path, True), "connect", server, warnings)
    summary = _summary_connect(impl, server_name, bool(commands), path, False)
    return ConnectPlan(spec.id, server_name, commands, edits, summary, "connect", server, warnings)


def plan_connect(
    agent: str,
    server_name: str,
    server: Server,
    *,
    os_family: OsFamily,
    home: str,
    existing_text: str | None,
    prefer_cli: bool,
    cli_available: bool,
    appdata: str | None = None,
    path: str | None = None,
) -> ConnectPlan:
    """Plan adding (or updating) ``server`` as ``server_name`` for ``agent``.

    Pure: nothing is read or written.  ``existing_text`` is the current content of the file to edit
    (``None`` if it does not exist).  That file is ``path`` when given, otherwise the primary
    ``config_path(agent, os_family, home)``.  Pass a later candidate (OpenCode's ``.jsonc``, Cline's legacy
    file) when that is the one that already exists.  When the agent's CLI can express the server and
    ``prefer_cli and cli_available``, ``commands`` holds the argv(s) to run; ``edits`` holds the merged file
    (the fallback, or the only way for agents without a usable CLI).
    """

    impl = _impl(agent)
    chosen = config_path(agent, os_family, home, appdata=appdata) if path is None else path
    return _plan_connect(impl, server_name, server, path=chosen, existing_text=existing_text, use_cli=prefer_cli and cli_available)


def _plan_disconnect(impl: _Impl, server_name: str, *, path: str | None, existing_text: str | None, use_cli: bool) -> ConnectPlan:
    _validate_name(server_name)
    spec = impl.spec
    if not _has_entry(impl, existing_text, server_name):
        return ConnectPlan(spec.id, server_name, [], [], f"{spec.name} has no MCP server '{server_name}'; nothing to remove", "disconnect", None, [])
    commands: list[Command] = []
    if use_cli and impl.cli is not None:
        commands = [Command(argv) for argv in impl.cli.remove(server_name)]
    edits: list[FileEdit] = []
    warnings: list[str] = []
    if path is not None:
        try:
            merged = merge_config(spec.id, existing_text, server_name, None)
        except ConfigError as exc:
            if not commands:
                raise
            warnings.append(f"file fallback unavailable: {exc}")
        else:
            if merged != existing_text:
                edits.append(FileEdit(path, merged))
    elif not commands:
        raise ValueError(f"{spec.name} has no MCP config file on this OS")
    if commands and impl.cli is not None:
        summary = f"Remove MCP server '{server_name}' from {spec.name} with `{spec.cli} mcp remove` ({impl.cli.where})"
    else:
        summary = f"Remove MCP server '{server_name}' from {spec.name} by updating {path}"
    return ConnectPlan(spec.id, server_name, commands, edits, summary, "disconnect", None, warnings)


def plan_disconnect(
    agent: str,
    server_name: str,
    *,
    os_family: OsFamily,
    home: str,
    existing_text: str | None,
    prefer_cli: bool,
    cli_available: bool,
    appdata: str | None = None,
    path: str | None = None,
) -> ConnectPlan:
    """Plan removing ``server_name`` from ``agent``.  Same conventions as :func:`plan_connect`.

    If the entry is not in ``existing_text`` the plan is empty (no commands, no edits).
    """

    impl = _impl(agent)
    chosen = config_path(agent, os_family, home, appdata=appdata) if path is None else path
    return _plan_disconnect(impl, server_name, path=chosen, existing_text=existing_text, use_cli=prefer_cli and cli_available)


# ---------------------------------------------------------------------------
# Host helpers (the Mac this server runs on)
# ---------------------------------------------------------------------------

_BASE_BIN_DIRS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "~/.npm-global/bin", "~/.bun/bin")
_BASE_APP_DIRS = ("/Applications", "~/Applications")


def _host_os_family() -> OsFamily:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("win"):
        return "windows"
    return "linux"


def _real_home(home: str | None) -> str:
    return home if home is not None else os.path.expanduser("~")


def _expand(path: str, home: str) -> str:
    return os.path.join(home, path[2:]) if path.startswith("~/") else path


def _bin_dirs(home: str, extra: Iterable[str] = ()) -> list[str]:
    dirs = [_expand(d, home) for d in _BASE_BIN_DIRS]
    dirs += [os.path.join(home, d) for d in extra]
    return dirs


def find_cli(binary: str, home: str | None = None, *, search_dirs: Sequence[str] | None = None, extra_dirs: Iterable[str] = ()) -> str | None:
    """Absolute path of ``binary`` or ``None``.

    Looks in the usual install locations first (``~/.local/bin``, ``/opt/homebrew/bin``, ``/usr/local/bin``,
    ``~/.npm-global/bin``, ``~/.bun/bin`` + ``extra_dirs`` relative to home), then falls back to ``PATH``.  Passing
    ``search_dirs`` restricts the search to exactly those directories (no PATH lookup): used by tests.
    """

    home_dir = _real_home(home)
    dirs = list(search_dirs) if search_dirs is not None else _bin_dirs(home_dir, extra_dirs)
    for directory in dirs:
        candidate = os.path.join(directory, binary)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    if search_dirs is None:
        return shutil.which(binary)
    return None


def _env_override(agent: str, os_family: str) -> list[str] | None:
    """Locations an environment variable moves the config to (real home only)."""

    env = os.environ
    join = lambda root, *parts: _join(os_family, root, *parts)  # noqa: E731
    if agent == "claude-code" and env.get("CLAUDE_CONFIG_DIR"):
        return [join(env["CLAUDE_CONFIG_DIR"], ".claude.json")]
    if agent == "codex" and env.get("CODEX_HOME"):
        return [join(env["CODEX_HOME"], "config.toml")]
    if agent == "grok" and env.get("GROK_HOME"):
        return [join(env["GROK_HOME"], "config.toml")]
    if agent == "copilot" and env.get("COPILOT_HOME"):
        return [join(env["COPILOT_HOME"], "mcp-config.json")]
    if agent == "cline":
        if env.get("CLINE_MCP_SETTINGS_PATH"):
            return [env["CLINE_MCP_SETTINGS_PATH"]]
        if env.get("CLINE_DATA_DIR"):
            return [join(env["CLINE_DATA_DIR"], "settings", "cline_mcp_settings.json")]
        if env.get("CLINE_DIR"):
            return [join(env["CLINE_DIR"], "data", "settings", "cline_mcp_settings.json")]
    if os_family != "windows" and env.get("XDG_CONFIG_HOME"):
        if agent == "devin":
            return [join(env["XDG_CONFIG_HOME"], "devin", "mcp_config.json")]
        if agent == "zed":
            return [join(env["XDG_CONFIG_HOME"], "zed", "settings.json")]
        if agent == "opencode":
            return [join(env["XDG_CONFIG_HOME"], "opencode", "opencode.json"), join(env["XDG_CONFIG_HOME"], "opencode", "opencode.jsonc")]
    return None


def _host_candidates(impl: _Impl, home: str | None) -> list[str]:
    os_family = _host_os_family()
    candidates = _locations(impl, os_family, _real_home(home), None)
    if home is None:
        override = _env_override(impl.spec.id, os_family)
        if override:
            # an override replaces the primary location; other candidates (Cline's legacy file) stay
            return override + candidates[1:] if impl.spec.id == "cline" else override
    return candidates


def read_config_text(path: str) -> str | None:
    """File text as written (no newline translation), or ``None`` if the file does not exist."""

    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except (FileNotFoundError, IsADirectoryError):
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"{path} is not UTF-8 text (re-save it as UTF-8)") from None


def resolve_config_path(agent: str, home: str | None = None) -> str | None:
    """The file to edit on this host: the first existing candidate, else the primary location.

    With ``home=None`` (the real home) environment overrides such as ``CLAUDE_CONFIG_DIR``/``CODEX_HOME``/``GROK_HOME`` apply.
    """

    candidates = _host_candidates(_impl(agent), home)
    for path in candidates:
        if os.path.exists(path):
            return path
    return candidates[0] if candidates else None


def is_configured(agent: str, server_name: str = DEFAULT_SERVER_NAME, home: str | None = None) -> bool:
    """Is ``server_name`` present in ``agent``'s config on this host?  Never raises for unreadable configs."""

    impl = _impl(agent)
    for path in _host_candidates(impl, home):
        try:
            if _has_entry(impl, read_config_text(path), server_name):
                return True
        except (ConfigError, OSError, UnicodeDecodeError):
            continue
    return False


def _marker_exists(home_dir: str, marker: str, xdg: str | None) -> bool:
    """Whether an install marker is on disk.

    Markers are home-relative (``.config/zed``).  When ``XDG_CONFIG_HOME`` is set it replaces ``~/.config``,
    matching where :func:`resolve_config_path` will edit.
    """

    if xdg and marker.startswith(".config/"):
        tail = marker.split("/")[1:]
        return bool(tail) and os.path.exists(os.path.join(xdg, *tail))
    return os.path.exists(os.path.join(home_dir, *marker.split("/")))


def detect_agents(
    home: str | None = None,
    *,
    server_name: str = DEFAULT_SERVER_NAME,
    search_dirs: Sequence[str] | None = None,
    applications_dirs: Sequence[str] | None = None,
) -> list[dict]:
    """``[{"id", "name", "detected", "configured", "notes", ...}]`` for every known agent.

    ``detected``: its CLI is in a common install location (or on PATH), its app bundle is in /Applications or
    ~/Applications, or its config directory exists.  ``configured``: ``server_name`` is in its config.  The result also
    carries ``cli`` (absolute path or ``None``) and ``config_path``.  ``search_dirs``/``applications_dirs`` replace the
    default CLI and app directories (and disable the PATH lookup); tests use them to stay hermetic.
    """

    home_dir = _real_home(home)
    app_dirs = list(applications_dirs) if applications_dirs is not None else [_expand(d, home_dir) for d in _BASE_APP_DIRS]
    # home=None is the real home, so XDG_CONFIG_HOME relocates ~/.config the same way config resolution does.
    xdg = os.environ.get("XDG_CONFIG_HOME") if home is None and _host_os_family() != "windows" else None
    results: list[dict] = []
    for impl in _IMPL_LIST:
        det = impl.detect
        spec = impl.spec
        cli_path = find_cli(spec.cli, home, search_dirs=search_dirs, extra_dirs=det.bin_dirs) if spec.cli else None
        found = bool(cli_path)
        found = found or any(find_cli(b, home, search_dirs=search_dirs, extra_dirs=det.bin_dirs) for b in det.clis if b != spec.cli)
        found = found or any(os.path.isdir(os.path.join(d, app)) for d in app_dirs for app in det.apps)
        found = found or any(_marker_exists(home_dir, marker, xdg) for marker in det.markers)
        found = found or any(glob.glob(os.path.join(home_dir, *g.split("/"))) for g in det.globs)
        results.append(
            {
                "id": spec.id,
                "name": spec.name,
                "detected": found,
                "configured": is_configured(spec.id, server_name, home),
                "notes": spec.notes,
                "cli": cli_path,
                "config_path": resolve_config_path(spec.id, home),
            }
        )
    return results


def plan_connect_host(
    agent: str,
    server_name: str,
    server: Server,
    *,
    home: str | None = None,
    prefer_cli: bool = True,
    search_dirs: Sequence[str] | None = None,
) -> ConnectPlan:
    """:func:`plan_connect` for this Mac: reads the real config file and probes for the agent's CLI."""

    impl = _impl(agent)
    path = resolve_config_path(agent, home)
    text = read_config_text(path) if path else None
    cli = bool(impl.spec.cli and find_cli(impl.spec.cli, home, search_dirs=search_dirs, extra_dirs=impl.detect.bin_dirs))
    return _plan_connect(impl, server_name, server, path=path, existing_text=text, use_cli=prefer_cli and cli)


def plan_disconnect_host(
    agent: str,
    server_name: str = DEFAULT_SERVER_NAME,
    *,
    home: str | None = None,
    prefer_cli: bool = True,
    search_dirs: Sequence[str] | None = None,
) -> ConnectPlan:
    """:func:`plan_disconnect` for this Mac."""

    impl = _impl(agent)
    path = resolve_config_path(agent, home)
    text = read_config_text(path) if path else None
    cli = bool(impl.spec.cli and find_cli(impl.spec.cli, home, search_dirs=search_dirs, extra_dirs=impl.detect.bin_dirs))
    return _plan_disconnect(impl, server_name, path=path, existing_text=text, use_cli=prefer_cli and cli)


# ---------------------------------------------------------------------------
# apply_plan
# ---------------------------------------------------------------------------


def _write_atomic(path: str, text: str) -> str | None:
    """Replace ``path`` with ``text``; returns the backup path if a previous file was kept.

    Follows symlinks (dotfile managers), creates parent directories, preserves the file mode (new files are 0600
    because they may hold a token), writes a temp file next to it and renames.
    """

    real = os.path.realpath(path)
    parent = os.path.dirname(real)
    os.makedirs(parent, exist_ok=True)
    mode = 0o600
    backup = None
    if os.path.isfile(real):
        mode = stat.S_IMODE(os.stat(real).st_mode)
        backup = real + ".bak"
        shutil.copy2(real, backup)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=f".{os.path.basename(real)}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return backup


def _apply_edit(plan: ConnectPlan, edit: FileEdit) -> str:
    """Write one edit, re-merging against the file as it is *now* so a stale plan cannot clobber newer changes."""

    real = os.path.realpath(edit.path)
    current = read_config_text(real)
    if plan.action == "disconnect":
        content = merge_config(plan.agent, current, plan.server_name, None)
    elif plan.server is not None:
        content = merge_config(plan.agent, current, plan.server_name, plan.server)
    else:
        content = edit.content
    if current is not None and content == current:
        return f"{edit.path} is already up to date"
    backup = _write_atomic(edit.path, content)
    return f"updated {edit.path}" + (f" (previous version kept as {backup})" if backup else "")


def _cli_env(home: str | None) -> dict[str, str]:
    env = dict(os.environ)
    home_dir = _real_home(home)
    if home is not None:
        env["HOME"] = home
    extra = [d for d in _bin_dirs(home_dir, (".grok/bin", ".claude/local", ".opencode/bin", ".codeium/windsurf/bin")) if os.path.isdir(d)]
    env["PATH"] = os.pathsep.join(extra + [p for p in env.get("PATH", "").split(os.pathsep) if p])
    return env


def _scrub(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, "***")
    return text


async def _run_command(command: Command, *, timeout: float, home: str | None) -> str:
    argv = list(command.argv)
    exe = find_cli(argv[0], home, extra_dirs=(".grok/bin", ".claude/local", ".opencode/bin", ".codeium/windsurf/bin")) or argv[0]
    shown = command.redacted()
    try:
        proc = await asyncio.create_subprocess_exec(
            exe,
            *argv[1:],
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_cli_env(home),
        )
    except (FileNotFoundError, PermissionError) as exc:
        raise ConnectError(f"cannot run `{argv[0]}`: {exc.strerror or exc}") from None
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise ConnectError(f"`{shown}` timed out after {timeout:g}s") from None
    output = _scrub((stderr or stdout).decode("utf-8", "replace").strip(), command.secrets())
    if proc.returncode != 0:
        raise ConnectError(f"`{shown}` failed (exit {proc.returncode})" + (f": {output[-400:]}" if output else ""))
    return output


async def apply_plan(plan: ConnectPlan, *, home: str | None = None, timeout: float = 60.0) -> str:
    """Execute ``plan`` on this host and return a one-line result.

    ``commands`` run in order (argv only, no shell, each with ``timeout``); if one fails and the plan has ``edits``
    they are applied instead.  Edits are written atomically (parent directories created, the previous file kept next
    to it as ``<name>.bak``, symlinks followed, file mode preserved) after re-merging against the file's current
    content.  Raises :class:`ConnectError` when nothing worked.
    """

    if not plan.commands and not plan.edits:
        return plan.summary
    failure = None
    if plan.commands:
        try:
            for command in plan.commands:
                await _run_command(command, timeout=timeout, home=home)
        except ConnectError as exc:
            if not plan.edits:
                raise
            failure = str(exc)
        else:
            return f"{plan.summary} (ran {'; '.join(c.redacted() for c in plan.commands)})"
    results: list[str] = []
    try:
        for edit in plan.edits:
            results.append(await asyncio.to_thread(_apply_edit, plan, edit))
    except (OSError, ConfigError) as exc:
        message = f"could not update {', '.join(e.path for e in plan.edits)}: {exc}"
        raise ConnectError(f"{failure}; {message}" if failure else message) from None
    prefix = f"CLI failed ({failure}); " if failure else ""
    return prefix + f"{plan.summary}: " + "; ".join(results)
