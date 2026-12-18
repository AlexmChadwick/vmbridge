import asyncio
import copy
import json
import os
import random
import shlex
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:  # stdlib on 3.11+
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None

from parallels_mcp import connect
from parallels_mcp.connect import (
    AGENTS,
    DEFAULT_SERVER_NAME,
    Command,
    ConfigError,
    ConnectError,
    ConnectPlan,
    FileEdit,
    HttpServer,
    StdioServer,
    apply_plan,
    config_path,
    config_path_candidates,
    detect_agents,
    find_cli,
    is_configured,
    merge_config,
    plan_connect,
    plan_connect_host,
    plan_disconnect,
    plan_disconnect_host,
    render_entry,
    resolve_config_path,
)

TOML_AGENTS = ("codex", "grok")
JSON_AGENTS = tuple(a for a in AGENTS if a not in TOML_AGENTS)
CONTAINER = {"vscode": "servers", "opencode": "mcp", "zed": "context_servers", **{a: "mcp_servers" for a in TOML_AGENTS}}
CLI_AGENTS = ("claude-code", "codex", "gemini", "antigravity", "grok", "copilot")

STDIO = StdioServer("/opt/pp/parallels-pro-mcp", ["--serve", "--flag"], {"PP_TOKEN": "s3cret"})
STDIO_BARE = StdioServer("/opt/pp/parallels-pro-mcp", [])
HTTP = HttpServer("http://10.211.55.2:7865/mcp", {"Authorization": "Bearer tok-123"})
HTTP_BARE = HttpServer("https://example.com/mcp")
SERVERS = {"stdio": STDIO, "stdio-bare": STDIO_BARE, "http": HTTP, "http-bare": HTTP_BARE}


def container_key(agent: str) -> str:
    return CONTAINER.get(agent, "mcpServers")


# --- independent JSONC reader used as the oracle (deliberately not the module's regex approach) ----------


def strip_jsonc(text: str) -> str:
    """Remove comments and trailing commas with a character state machine."""

    if text.startswith("\ufeff"):
        text = text[1:]
    out: list[str] = []
    i, n, in_string = 0, len(text), False
    while i < n:
        c = text[i]
        if in_string:
            out.append(c)
            if c == "\\":
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_string = False
            i += 1
            continue
        if c == '"':
            in_string = True
            out.append(c)
            i += 1
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
        elif text.startswith("/*", i):
            i = text.index("*/", i + 2) + 2
            out.append(" ")
        else:
            if c in "}]":
                k = len(out) - 1
                while k >= 0 and out[k] in " \t\r\n":
                    k -= 1
                if k >= 0 and out[k] == ",":
                    del out[k]
            out.append(c)
            i += 1
    return "".join(out)


def load_json(text: str):
    return json.loads(strip_jsonc(text))


def load_config(agent: str, text: str):
    if agent in TOML_AGENTS:
        return tomllib.loads(text)
    return load_json(text)


def servers_of(agent: str, text: str) -> dict:
    return (load_config(agent, text).get(container_key(agent)) or {})


# --- fixtures -------------------------------------------------------------------------------------------


def json_fixture(agent: str) -> str:
    doc: dict = {}
    if agent == "opencode":
        doc["$schema"] = "https://opencode.ai/config.json"
    doc["theme"] = "dark"
    doc[container_key(agent)] = {
        "other": {"command": "uvx", "args": ["kagi", "--x"], "env": {"K": "V"}},
        "remote": {"url": "https://e.com/mcp", "headers": {"X-Key": "1"}},
    }
    doc["editor"] = {"tabs": [1, 2, 3], "nested": {"a": None, "b": True, "c": 1.5, "d": "é"}}
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


TOML_FIXTURE = '''\
# my config
model = "gpt-5"
notify = ["say", "done"]

[features]
unified_exec = true

[mcp_servers.other]
command = "uvx"
args = ["kagi", "--x"]
# keep this comment

[mcp_servers.other.env]
TOKEN = "abc"

[projects."/Users/dev/code"]
trust_level = "trusted"
'''


def expected_entry(agent: str, server) -> dict:
    return render_entry(agent, server)


def entry_in(agent: str, text: str, name: str = DEFAULT_SERVER_NAME):
    return servers_of(agent, text).get(name)


class TempHomeMixin:
    def make_home(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name).resolve()


# ---------------------------------------------------------------------------------------------------------


class RegistryTests(unittest.TestCase):
    def test_requested_agents_exist(self) -> None:
        for agent in ("claude-code", "claude-desktop", "codex", "gemini", "antigravity", "cursor", "vscode", "windsurf", "cline"):
            self.assertIn(agent, AGENTS)

    def test_specs_are_complete_and_keyed_by_id(self) -> None:
        for agent_id, spec in AGENTS.items():
            with self.subTest(agent=agent_id):
                self.assertEqual(spec.id, agent_id)
                self.assertTrue(spec.name)
                self.assertTrue(spec.docs_url.startswith("https://"))
                self.assertTrue(spec.notes)
                self.assertTrue(spec.supports_stdio or spec.supports_http)

    def test_cli_names(self) -> None:
        self.assertEqual({a for a, s in AGENTS.items() if s.cli}, set(CLI_AGENTS))
        self.assertEqual(AGENTS["claude-code"].cli, "claude")
        self.assertEqual(AGENTS["antigravity"].cli, "agy")

    def test_unknown_agent_is_a_value_error(self) -> None:
        with self.assertRaises(ValueError):
            config_path("nope", "macos", "/Users/a")
        with self.assertRaises(ValueError):
            merge_config("nope", None, "x", None)
        with self.assertRaises(ValueError):
            render_entry("nope", STDIO)


class ConfigPathTests(unittest.TestCase):
    MAC = {
        "claude-code": "/Users/dev/.claude.json",
        "claude-desktop": "/Users/dev/Library/Application Support/Claude/claude_desktop_config.json",
        "codex": "/Users/dev/.codex/config.toml",
        "gemini": "/Users/dev/.gemini/settings.json",
        "antigravity": "/Users/dev/.gemini/config/mcp_config.json",
        "cursor": "/Users/dev/.cursor/mcp.json",
        "vscode": "/Users/dev/Library/Application Support/Code/User/mcp.json",
        "windsurf": "/Users/dev/.codeium/windsurf/mcp_config.json",
        "cline": "/Users/dev/.cline/data/settings/cline_mcp_settings.json",
        "grok": "/Users/dev/.grok/config.toml",
        "devin": "/Users/dev/.config/devin/mcp_config.json",
        "opencode": "/Users/dev/.config/opencode/opencode.json",
        "kiro": "/Users/dev/.kiro/settings/mcp.json",
        "zed": "/Users/dev/.config/zed/settings.json",
        "copilot": "/Users/dev/.copilot/mcp-config.json",
    }
    LINUX_DIFFERENT = {
        "claude-desktop": "/home/dev/.config/Claude/claude_desktop_config.json",
        "vscode": "/home/dev/.config/Code/User/mcp.json",
    }
    WINDOWS = {
        "claude-code": r"C:\Users\dev\.claude.json",
        "claude-desktop": r"C:\Users\dev\AppData\Roaming\Claude\claude_desktop_config.json",
        "codex": r"C:\Users\dev\.codex\config.toml",
        "gemini": r"C:\Users\dev\.gemini\settings.json",
        "antigravity": r"C:\Users\dev\.gemini\config\mcp_config.json",
        "cursor": r"C:\Users\dev\.cursor\mcp.json",
        "vscode": r"C:\Users\dev\AppData\Roaming\Code\User\mcp.json",
        "windsurf": r"C:\Users\dev\.codeium\windsurf\mcp_config.json",
        "cline": r"C:\Users\dev\.cline\data\settings\cline_mcp_settings.json",
        "grok": r"C:\Users\dev\.grok\config.toml",
        "devin": r"C:\Users\dev\AppData\Roaming\devin\mcp_config.json",
        "opencode": r"C:\Users\dev\.config\opencode\opencode.json",
        "kiro": r"C:\Users\dev\.kiro\settings\mcp.json",
        "zed": r"C:\Users\dev\AppData\Roaming\Zed\settings.json",
        "copilot": r"C:\Users\dev\.copilot\mcp-config.json",
    }

    def test_table_covers_every_agent(self) -> None:
        self.assertEqual(set(self.MAC), set(AGENTS))
        self.assertEqual(set(self.WINDOWS), set(AGENTS))

    def test_macos(self) -> None:
        for agent, expected in self.MAC.items():
            with self.subTest(agent=agent):
                self.assertEqual(config_path(agent, "macos", "/Users/dev"), expected)

    def test_linux(self) -> None:
        for agent, expected in self.MAC.items():
            expected = self.LINUX_DIFFERENT.get(agent, expected.replace("/Users/dev", "/home/dev"))
            with self.subTest(agent=agent):
                self.assertEqual(config_path(agent, "linux", "/home/dev"), expected)

    def test_windows_uses_backslashes_and_appdata(self) -> None:
        for agent, expected in self.WINDOWS.items():
            with self.subTest(agent=agent):
                path = config_path(agent, "windows", r"C:\Users\dev")
                self.assertEqual(path, expected)
                self.assertNotIn("/", path)

    def test_windows_appdata_argument_and_home_normalisation(self) -> None:
        self.assertEqual(
            config_path("claude-desktop", "windows", r"C:\Users\dev", appdata=r"D:\Roaming"),
            r"D:\Roaming\Claude\claude_desktop_config.json",
        )
        self.assertEqual(config_path("vscode", "windows", "C:/Users/dev"), r"C:\Users\dev\AppData\Roaming\Code\User\mcp.json")
        self.assertEqual(config_path("cursor", "windows", "C:\\Users\\dev\\"), r"C:\Users\dev\.cursor\mcp.json")
        self.assertEqual(config_path("cursor", "macos", "/Users/dev/"), "/Users/dev/.cursor/mcp.json")
        # %APPDATA% is irrelevant for home-relative files
        self.assertEqual(config_path("cursor", "windows", r"C:\Users\dev", appdata=r"D:\Roaming"), r"C:\Users\dev\.cursor\mcp.json")

    def test_home_with_spaces(self) -> None:
        self.assertEqual(config_path("codex", "windows", r"C:\Users\Dana Example"), r"C:\Users\Dana Example\.codex\config.toml")

    def test_candidates(self) -> None:
        for agent in AGENTS:
            candidates = config_path_candidates(agent, "macos", "/Users/dev")
            self.assertEqual(candidates[0], config_path(agent, "macos", "/Users/dev"))
            self.assertEqual(len(candidates), len(set(candidates)))
        self.assertEqual(
            config_path_candidates("opencode", "macos", "/Users/dev"),
            ["/Users/dev/.config/opencode/opencode.json", "/Users/dev/.config/opencode/opencode.jsonc"],
        )
        self.assertEqual(
            config_path_candidates("cline", "windows", r"C:\Users\dev"),
            [
                r"C:\Users\dev\.cline\data\settings\cline_mcp_settings.json",
                r"C:\Users\dev\AppData\Roaming\Code\User\globalStorage\saoudrizwan.claude-dev\settings\cline_mcp_settings.json",
            ],
        )
        self.assertEqual(
            config_path_candidates("cline", "macos", "/Users/dev")[1],
            "/Users/dev/Library/Application Support/Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json",
        )

    def test_unknown_os_is_a_value_error(self) -> None:
        with self.assertRaises(ValueError):
            config_path("cursor", "plan9", "/home/x")  # type: ignore[arg-type]

    def test_paths_are_pure(self) -> None:
        with mock.patch("builtins.open", side_effect=AssertionError("touched the filesystem")), mock.patch(
            "os.path.exists", side_effect=AssertionError("touched the filesystem")
        ):
            for agent in AGENTS:
                config_path(agent, "windows", r"C:\Users\dev")
                config_path_candidates(agent, "linux", "/home/x")


class RenderEntryTests(unittest.TestCase):
    # entry for STDIO = StdioServer("/opt/pp/parallels-pro-mcp", ["--serve", "--flag"], {"PP_TOKEN": "s3cret"})
    STDIO_PLAIN = {"command": "/opt/pp/parallels-pro-mcp", "args": ["--serve", "--flag"], "env": {"PP_TOKEN": "s3cret"}}
    STDIO_EXPECTED = {
        "claude-code": {"type": "stdio", **STDIO_PLAIN},
        "claude-desktop": STDIO_PLAIN,
        "codex": STDIO_PLAIN,
        "gemini": STDIO_PLAIN,
        "antigravity": STDIO_PLAIN,
        "cursor": STDIO_PLAIN,
        "vscode": {"type": "stdio", **STDIO_PLAIN},
        "windsurf": STDIO_PLAIN,
        "cline": STDIO_PLAIN,
        "grok": STDIO_PLAIN,
        "devin": STDIO_PLAIN,
        "opencode": {
            "type": "local",
            "command": ["/opt/pp/parallels-pro-mcp", "--serve", "--flag"],
            "enabled": True,
            "environment": {"PP_TOKEN": "s3cret"},
        },
        "kiro": STDIO_PLAIN,
        "zed": STDIO_PLAIN,
        "copilot": {"type": "local", **STDIO_PLAIN, "tools": ["*"]},
    }
    URL = "http://10.211.55.2:7865/mcp"
    HDR = {"Authorization": "Bearer tok-123"}
    HTTP_EXPECTED = {
        "claude-code": {"type": "http", "url": URL, "headers": HDR},
        "claude-desktop": {
            "command": "npx",
            "args": ["-y", "mcp-remote", URL, "--header", "Authorization:${MCP_HEADER_AUTHORIZATION}", "--allow-http"],
            "env": {"MCP_HEADER_AUTHORIZATION": "Bearer tok-123"},
        },
        "codex": {"url": URL, "http_headers": HDR},
        "gemini": {"httpUrl": URL, "headers": HDR},
        "antigravity": {"serverUrl": URL, "headers": HDR},
        "cursor": {"url": URL, "headers": HDR},
        "vscode": {"type": "http", "url": URL, "headers": HDR},
        "windsurf": {"serverUrl": URL, "headers": HDR},
        "cline": {"type": "streamableHttp", "url": URL, "headers": HDR},
        "grok": {"url": URL, "headers": HDR},
        "devin": {"url": URL, "headers": HDR},
        "opencode": {"type": "remote", "url": URL, "enabled": True, "headers": HDR},
        "kiro": {"url": URL, "headers": HDR},
        "zed": {"url": URL, "headers": HDR},
        "copilot": {"type": "http", "url": URL, "headers": HDR, "tools": ["*"]},
    }

    def test_tables_cover_every_agent(self) -> None:
        self.assertEqual(set(self.STDIO_EXPECTED), set(AGENTS))
        self.assertEqual(set(self.HTTP_EXPECTED), set(AGENTS))

    def test_stdio_entries(self) -> None:
        for agent, expected in self.STDIO_EXPECTED.items():
            with self.subTest(agent=agent):
                self.assertEqual(render_entry(agent, STDIO), expected)

    def test_http_entries(self) -> None:
        for agent, expected in self.HTTP_EXPECTED.items():
            with self.subTest(agent=agent):
                self.assertEqual(render_entry(agent, HTTP), expected)

    def test_bare_servers_have_no_empty_noise(self) -> None:
        for agent in AGENTS:
            with self.subTest(agent=agent):
                stdio = render_entry(agent, STDIO_BARE)
                if agent in TOML_AGENTS:
                    self.assertEqual(stdio, {"command": "/opt/pp/parallels-pro-mcp"})
                self.assertNotIn("headers", render_entry(agent, HTTP_BARE))
                self.assertNotIn("http_headers", render_entry(agent, HTTP_BARE))

    def test_claude_code_matches_what_the_cli_writes(self) -> None:
        # `claude mcp add` records args and env even when empty (verified against claude 2.1.236).
        self.assertEqual(render_entry("claude-code", STDIO_BARE), {"type": "stdio", "command": "/opt/pp/parallels-pro-mcp", "args": [], "env": {}})
        self.assertEqual(render_entry("claude-code", HTTP_BARE), {"type": "http", "url": "https://example.com/mcp"})

    def test_claude_desktop_bridge(self) -> None:
        https = render_entry("claude-desktop", HttpServer("https://h.example/mcp", {"Authorization": "Bearer x", "X-Api-Key": "k"}))
        self.assertEqual(https["command"], "npx")
        self.assertNotIn("--allow-http", https["args"])
        self.assertEqual(https["env"], {"MCP_HEADER_AUTHORIZATION": "Bearer x", "MCP_HEADER_X_API_KEY": "k"})
        # no secret, and no space, ever ends up inside an argument (Claude Desktop on Windows mangles those)
        self.assertFalse(any("Bearer" in a or " " in a for a in https["args"]))
        self.assertIn("X-Api-Key:${MCP_HEADER_X_API_KEY}", https["args"])

    def test_opencode_command_is_one_array(self) -> None:
        entry = render_entry("opencode", StdioServer("uv", ["run", "--directory", "/my repo", "parallels-pro-mcp"]))
        self.assertEqual(entry["command"], ["uv", "run", "--directory", "/my repo", "parallels-pro-mcp"])
        self.assertNotIn("environment", entry)

    def test_rendering_does_not_alias_the_server(self) -> None:
        server = StdioServer("/x", ["a"], {"K": "V"})
        for agent in AGENTS:
            entry = render_entry(agent, server)
            json.dumps(entry)  # plain data
            for value in entry.values():
                if isinstance(value, list):
                    value.append("mutated")
                if isinstance(value, dict):
                    value["mutated"] = "x"
        self.assertEqual(server.args, ["a"])
        self.assertEqual(server.env, {"K": "V"})

    def test_validation(self) -> None:
        for bad in (
            StdioServer("", []),
            StdioServer("  ", []),
            StdioServer("x", ["ok"], {"BAD KEY": "v"}),
            StdioServer("x", ["ok"], {"-flag": "v"}),
            StdioServer("x\n", []),
            StdioServer("--version", []),
            StdioServer(" -x", []),
            HttpServer("ftp://x/mcp"),
            HttpServer("not a url"),
            HttpServer("http://x/mcp", {"Bad Header": "v"}),
            HttpServer("http://x/mcp", {"Authorization": "Bearer x\r\nX-Evil: 1"}),
            HttpServer("http://x/mcp\n"),
        ):
            with self.subTest(server=repr(bad)):
                with self.assertRaises(ValueError):
                    render_entry("cursor", bad)

    def test_unsupported_server_kind_is_rejected(self) -> None:
        spec = AGENTS["cursor"]
        with mock.patch.dict(connect.AGENTS, {"cursor": connect.AgentSpec(**{**spec.__dict__, "supports_http": False})}):
            # the registry (not the AGENTS mirror) is authoritative; flip it there
            impl = connect._IMPLS["cursor"]
            flipped = connect._Impl(**{**impl.__dict__, "spec": connect.AgentSpec(**{**impl.spec.__dict__, "supports_http": False})})
            with mock.patch.dict(connect._IMPLS, {"cursor": flipped}):
                with self.assertRaises(ValueError):
                    render_entry("cursor", HTTP)
                self.assertEqual(render_entry("cursor", STDIO)["command"], "/opt/pp/parallels-pro-mcp")

    def test_reprs_do_not_leak_secrets(self) -> None:
        secret = "SECRET-VALUE-123"
        server_http = HttpServer("http://h/mcp", {"Authorization": f"Bearer {secret}"})
        server_stdio = StdioServer("x", [], {"TOKEN": secret})
        self.assertNotIn(secret, repr(server_http))
        self.assertNotIn(secret, repr(server_stdio))
        plan = plan_connect(
            "cursor", "parallels", server_http, os_family="macos", home="/Users/a", existing_text=None, prefer_cli=False, cli_available=False
        )
        self.assertNotIn(secret, repr(plan))
        self.assertNotIn(secret, plan.summary)
        plan = plan_connect(
            "claude-code", "parallels", server_http, os_family="macos", home="/Users/a", existing_text=None, prefer_cli=True, cli_available=True
        )
        self.assertNotIn(secret, repr(plan))
        self.assertIn(secret, plan.commands[0].argv[-1])  # the real argv still carries it


class CommandTests(unittest.TestCase):
    def test_redaction(self) -> None:
        command = Command(["claude", "mcp", "add", "--env", "K=SECRET1", "--header", "Authorization: Bearer SECRET2", "n", "--", "uv", "-e", "A=B"])
        self.assertEqual(command.secrets(), ["SECRET1", "Bearer SECRET2"])
        shown = command.redacted()
        self.assertNotIn("SECRET", shown)
        self.assertIn("K=***", shown)
        self.assertIn("'Authorization: ***'", shown)
        self.assertTrue(shown.endswith("-- uv -e A=B"))  # flags after `--` belong to the server, not to us
        self.assertNotIn("SECRET", repr(command))

    def test_to_shell(self) -> None:
        command = Command(["claude", "mcp", "add", "--transport", "http", "--scope", "user", "parallels", "http://10.0.0.2:7865/mcp", "--header", "Authorization: Bearer tok"])
        self.assertEqual(
            command.to_shell(),
            "claude mcp add --transport http --scope user parallels http://10.0.0.2:7865/mcp --header 'Authorization: Bearer tok'",
        )
        self.assertEqual(
            command.to_shell("windows"),
            'claude mcp add --transport http --scope user parallels http://10.0.0.2:7865/mcp --header "Authorization: Bearer tok"',
        )
        tricky = Command(["x", "a b", "it's", 'say "hi"', "$(id)", ""])
        self.assertEqual(shlex.split(tricky.to_shell()), tricky.argv)  # POSIX: round-trips through a shell's word splitting
        self.assertEqual(tricky.to_shell("windows"), 'x "a b" it\'s "say \\"hi\\"" $(id) ""')

    def test_value_less_flags(self) -> None:
        self.assertEqual(Command(["x", "--env"]).secrets(), [])
        self.assertEqual(Command(["x", "--env", "NOEQUALS"]).secrets(), [])


# ---------------------------------------------------------------------------------------------------------
# JSON merging
# ---------------------------------------------------------------------------------------------------------


class JsonMergeTests(unittest.TestCase):
    def test_add_into_missing_or_blank_file(self) -> None:
        for agent in JSON_AGENTS:
            for kind, server in SERVERS.items():
                for text in (None, "", "  \n\t\n"):
                    with self.subTest(agent=agent, kind=kind, text=text):
                        out = merge_config(agent, text, "parallels", server)
                        data = json.loads(out)  # a fresh file is strict JSON
                        self.assertEqual(data[container_key(agent)], {"parallels": render_entry(agent, server)})
                        self.assertTrue(out.endswith("\n"))
                        self.assertIn('\n  "', out)  # 2-space indent
        # OpenCode starts new files with its $schema
        self.assertEqual(json.loads(merge_config("opencode", None, "parallels", STDIO))["$schema"], "https://opencode.ai/config.json")

    def test_remove_from_missing_file_is_a_valid_empty_config(self) -> None:
        for agent in JSON_AGENTS:
            with self.subTest(agent=agent):
                data = json.loads(merge_config(agent, None, "parallels", None))
                self.assertEqual(data, {container_key(agent): {}})

    def test_add_update_remove_preserve_everything_else(self) -> None:
        for agent in JSON_AGENTS:
            for kind, server in SERVERS.items():
                with self.subTest(agent=agent, kind=kind):
                    original = json_fixture(agent)
                    before = json.loads(original)
                    added = merge_config(agent, original, "parallels", server)
                    after = json.loads(added)
                    self.assertEqual(after[container_key(agent)]["parallels"], render_entry(agent, server))
                    expected = copy.deepcopy(before)
                    expected[container_key(agent)]["parallels"] = render_entry(agent, server)
                    self.assertEqual(after, expected)
                    # key order of everything untouched survives, ours comes last
                    self.assertEqual(list(after), list(before))
                    self.assertEqual(list(after[container_key(agent)]), [*before[container_key(agent)], "parallels"])
                    # byte-for-byte: removing it again gives back the very same file
                    self.assertEqual(merge_config(agent, added, "parallels", None), original)
                    # re-adding the same thing is a no-op
                    self.assertEqual(merge_config(agent, added, "parallels", server), added)
                    # updating swaps the entry in place and nothing else
                    other = HttpServer("https://elsewhere.example/mcp", {"X": "1"}) if kind.startswith("stdio") else STDIO
                    updated = merge_config(agent, added, "parallels", other)
                    expected[container_key(agent)]["parallels"] = render_entry(agent, other)
                    self.assertEqual(json.loads(updated), expected)
                    self.assertEqual(list(json.loads(updated)[container_key(agent)]), [*before[container_key(agent)], "parallels"])
                    self.assertEqual(merge_config(agent, updated, "parallels", None), original)

    def test_update_in_the_middle_keeps_position(self) -> None:
        for agent in JSON_AGENTS:
            with self.subTest(agent=agent):
                key = container_key(agent)
                doc = {key: {"a": {"command": "a"}, "parallels": {"command": "old"}, "z": {"command": "z"}}, "keep": [1]}
                text = json.dumps(doc, indent=2) + "\n"
                out = merge_config(agent, text, "parallels", STDIO)
                data = json.loads(out)
                self.assertEqual(list(data[key]), ["a", "parallels", "z"])
                self.assertEqual(data[key]["parallels"], render_entry(agent, STDIO))
                self.assertEqual((data[key]["a"], data[key]["z"], data["keep"]), ({"command": "a"}, {"command": "z"}, [1]))
                removed = json.loads(merge_config(agent, out, "parallels", None))
                self.assertEqual(removed, {key: {"a": {"command": "a"}, "z": {"command": "z"}}, "keep": [1]})

    def test_remove_missing_entry_returns_the_text_unchanged(self) -> None:
        for agent in JSON_AGENTS:
            with self.subTest(agent=agent):
                text = json_fixture(agent)
                self.assertIs(merge_config(agent, text, "parallels", None), text)
                self.assertEqual(merge_config(agent, "{}", "parallels", None), "{}")

    def test_container_missing_or_empty(self) -> None:
        for agent in JSON_AGENTS:
            key = container_key(agent)
            with self.subTest(agent=agent, case="missing"):
                out = merge_config(agent, '{\n  "theme": "dark"\n}\n', "parallels", STDIO)
                self.assertEqual(json.loads(out), {"theme": "dark", key: {"parallels": render_entry(agent, STDIO)}})
                self.assertIn('"theme": "dark",', out)
            with self.subTest(agent=agent, case="empty"):
                out = merge_config(agent, f'{{\n  "{key}": {{}}\n}}\n', "parallels", STDIO)
                self.assertEqual(json.loads(out), {key: {"parallels": render_entry(agent, STDIO)}})
                self.assertEqual(merge_config(agent, out, "parallels", None), f'{{\n  "{key}": {{}}\n}}\n')
            with self.subTest(agent=agent, case="empty document"):
                out = merge_config(agent, "{}", "parallels", STDIO)
                self.assertEqual(json.loads(out), {key: {"parallels": render_entry(agent, STDIO)}})

    def test_removing_the_only_server_leaves_an_empty_object(self) -> None:
        text = '{\n  "mcpServers": {\n    "parallels": {\n      "command": "x"\n    }\n  },\n  "k": 1\n}\n'
        self.assertEqual(merge_config("cursor", text, "parallels", None), '{\n  "mcpServers": {},\n  "k": 1\n}\n')

    def test_indentation_style_is_kept(self) -> None:
        base = json.loads(json_fixture("cursor"))
        for label, indent in (("4 spaces", 4), ("tab", "\t"), ("1 space", 1)):
            with self.subTest(indent=label):
                text = json.dumps(base, indent=indent) + "\n"
                added = merge_config("cursor", text, "parallels", STDIO)
                member_lines = [line for line in added.splitlines() if line.lstrip().startswith('"parallels"')]
                unit = indent if isinstance(indent, str) else " " * indent
                self.assertEqual(member_lines, [unit * 2 + '"parallels": {'])
                self.assertEqual(merge_config("cursor", added, "parallels", None), text)

    def test_a_leading_block_comment_does_not_decide_the_indentation(self) -> None:
        text = '/**\n * My MCP servers\n */\n{\n    "mcpServers": {}\n}\n'
        out = merge_config("cursor", text, "parallels", STDIO_BARE)
        self.assertIn('\n        "parallels": {\n            "command"', out)  # 4-space file: 2 levels = 8 spaces
        self.assertTrue(out.startswith("/**\n * My MCP servers\n */\n"))
        self.assertEqual(merge_config("cursor", out, "parallels", None), text)

    def test_crlf_and_missing_final_newline(self) -> None:
        text = json.dumps(json.loads(json_fixture("cursor")), indent=2).replace("\n", "\r\n")  # no trailing newline either
        added = merge_config("cursor", text, "parallels", STDIO)
        self.assertNotRegex(added, r"(?<!\r)\n")  # every newline we wrote is CRLF
        self.assertFalse(added.endswith("\n"))
        self.assertEqual(merge_config("cursor", added, "parallels", None), text)

    def test_bom_is_preserved(self) -> None:
        text = "\ufeff" + json_fixture("cursor")
        added = merge_config("cursor", text, "parallels", STDIO)
        self.assertTrue(added.startswith("\ufeff{"))
        self.assertEqual(merge_config("cursor", added, "parallels", None), text)

    def test_one_line_file_is_reformatted(self) -> None:
        out = merge_config("cursor", '{"mcpServers":{"a":{"command":"a"}},"x":1}', "parallels", STDIO)
        self.assertEqual(json.loads(out), {"mcpServers": {"a": {"command": "a"}, "parallels": render_entry("cursor", STDIO)}, "x": 1})
        self.assertIn('\n  "x": 1', out)

    def test_comments_and_trailing_commas_survive(self) -> None:
        text = """\
// Cursor MCP servers
{
  /* editor */
  "theme": "dark", // keep me
  "mcpServers": {
    // the other one
    "other": {
      "command": "uvx", // run it
      "args": ["x",],
    }, // trailing comma ahead
    /* inline */ "remote": { "url": "https://e.com/mcp" },
  },
  "tail": [1, 2, 3,], // done
}
"""
        added = merge_config("cursor", text, "parallels", STDIO)
        data = load_json(added)
        self.assertEqual(data["mcpServers"]["parallels"], render_entry("cursor", STDIO))
        self.assertEqual(list(data["mcpServers"]), ["other", "remote", "parallels"])
        for comment in ("// Cursor MCP servers", "/* editor */", "// keep me", "// the other one", "// run it", "// trailing comma ahead", "/* inline */", "// done"):
            self.assertIn(comment, added)
        self.assertTrue(added.startswith(text[: text.index('"remote"')]))
        self.assertIn("    },\n", added)  # the trailing-comma style carries over to our member
        self.assertEqual(merge_config("cursor", added, "parallels", None), text)
        replaced = merge_config("cursor", added, "parallels", HTTP)
        self.assertEqual(load_json(replaced)["mcpServers"]["parallels"], render_entry("cursor", HTTP))
        self.assertEqual(merge_config("cursor", replaced, "parallels", None), text)

    def test_comment_after_the_last_member_stays_with_it(self) -> None:
        text = '{\n  "mcpServers": {\n    "a": {"command": "a"} // the only one\n  }\n}\n'
        added = merge_config("cursor", text, "parallels", STDIO)
        self.assertIn('"a": {"command": "a"}, // the only one\n    "parallels": {', added)
        self.assertEqual(load_json(added)["mcpServers"]["a"], {"command": "a"})
        self.assertEqual(merge_config("cursor", added, "parallels", None), text)

    def test_empty_object_with_a_comment(self) -> None:
        text = '{\n  "mcpServers": { /* none yet */ }\n}\n'
        added = merge_config("cursor", text, "parallels", STDIO)
        self.assertIn("/* none yet */", added)
        self.assertEqual(load_json(added), {"mcpServers": {"parallels": render_entry("cursor", STDIO)}})
        removed = merge_config("cursor", added, "parallels", None)
        self.assertIn("/* none yet */", removed)
        self.assertEqual(load_json(removed), {"mcpServers": {}})

    def test_inline_objects(self) -> None:
        text = '{"theme": "dark",\n "mcpServers": {"a": {"command": "a"}, "b": {"command": "b"}}\n}\n'
        added = merge_config("cursor", text, "parallels", STDIO_BARE)
        self.assertEqual(list(json.loads(added)["mcpServers"]), ["a", "b", "parallels"])
        removed = merge_config("cursor", merge_config("cursor", added, "a", None), "b", None)
        self.assertEqual(json.loads(removed)["mcpServers"], {"parallels": render_entry("cursor", STDIO_BARE)})

    def test_remove_first_middle_last(self) -> None:
        servers = {name: {"command": name} for name in ("a", "b", "c", "d")}
        for trailing in (False, True):
            for removed_name in servers:
                with self.subTest(trailing=trailing, removed=removed_name):
                    body = ",\n".join(f'    "{n}": {{"command": "{n}"}}' for n in servers) + (",\n" if trailing else "\n")
                    text = f'{{\n  "mcpServers": {{\n{body}  }}\n}}\n'
                    out = merge_config("cursor", text, removed_name, None)
                    self.assertEqual(load_json(out), {"mcpServers": {n: v for n, v in servers.items() if n != removed_name}})
                    self.assertNotIn(f'"{removed_name}"', out)

    def test_other_value_shapes_are_untouched(self) -> None:
        text = '{\n  "n": 1E3,\n  "f": 0.10,\n  "big": 12345678901234567890,\n  "u": "\\u00e9\\n",\n  "mcpServers": {}\n}\n'
        added = merge_config("cursor", text, "parallels", STDIO_BARE)
        for token in ('"n": 1E3,', '"f": 0.10,', '"big": 12345678901234567890,', '"u": "\\u00e9\\n",'):
            self.assertIn(token, added)

    def test_unicode_values_are_written_as_utf8(self) -> None:
        out = merge_config("cursor", None, "parallels", StdioServer("/Users/zoë/bin/parallels-pro-mcp", ["--name", "日本"]))
        self.assertIn("zoë", out)
        self.assertIn("日本", out)

    def test_windows_paths_round_trip(self) -> None:
        out = merge_config("cursor", None, "parallels", StdioServer(r"C:\Program Files\pp\parallels-pro-mcp.exe", []))
        self.assertEqual(json.loads(out)["mcpServers"]["parallels"]["command"], r"C:\Program Files\pp\parallels-pro-mcp.exe")

    def test_errors_instead_of_guessing(self) -> None:
        for bad in ('{"mcpServers": ', "{'single': 1}", "not json", "[1, 2]", '"string"', '{"a": 1} trailing', '{"a" 1}'):
            with self.subTest(text=bad):
                with self.assertRaises(ConfigError):
                    merge_config("cursor", bad, "parallels", STDIO)
        with self.assertRaises(ConfigError):
            merge_config("cursor", '{"mcpServers": []}', "parallels", STDIO)
        with self.assertRaises(ConfigError):
            merge_config("cursor", '{"mcpServers": {"parallels": 1}, "x": ', "parallels", None)
        self.assertTrue(issubclass(ConfigError, ValueError))

    def test_comments_only_file(self) -> None:
        out = merge_config("zed", "// Zed settings\n", "parallels", STDIO)
        self.assertTrue(out.startswith("// Zed settings\n{"))
        self.assertEqual(load_json(out), {"context_servers": {"parallels": render_entry("zed", STDIO)}})

    def test_realistic_zed_settings(self) -> None:
        text = """\
// Zed settings
//
// For information on how to configure Zed, see the Zed
// documentation: https://zed.dev/docs/configuring-zed
{
  "theme": {
    "mode": "system",
    "light": "One Light",
    "dark": "One Dark"
  },
  "context_servers": {
    "fetch": {
      "command": "uvx",
      "args": ["mcp-server-fetch"],
      "env": {}
    }
  },
  "buffer_font_size": 14, // px
}
"""
        added = merge_config("zed", text, "parallels", HTTP)
        data = load_json(added)
        self.assertEqual(data["context_servers"]["parallels"], {"url": HTTP.url, "headers": HTTP.headers})
        self.assertEqual(data["buffer_font_size"], 14)
        self.assertTrue(added.startswith(text[: text.index('    "fetch"')]))
        self.assertIn("// px", added)
        self.assertEqual(merge_config("zed", added, "parallels", None), text)

    def test_realistic_vscode_user_mcp_json_with_tabs_and_inputs(self) -> None:
        text = '{\n\t"servers": {\n\t\t"github": {\n\t\t\t"type": "http",\n\t\t\t"url": "https://api.githubcopilot.com/mcp"\n\t\t}\n\t},\n\t"inputs": []\n}\n'
        added = merge_config("vscode", text, "parallels", HTTP)
        data = json.loads(added)
        self.assertEqual(data["servers"]["parallels"], {"type": "http", "url": HTTP.url, "headers": HTTP.headers})
        self.assertEqual(data["inputs"], [])
        self.assertIn('\n\t\t"parallels": {\n\t\t\t"type": "http",', added)
        self.assertEqual(merge_config("vscode", added, "parallels", None), text)

    def test_nested_container_creation(self) -> None:
        out = connect._surgical_json('{\n  "a": 1\n}\n', ("x", "y"), "n", {"command": "c"})
        self.assertEqual(json.loads(out), {"a": 1, "x": {"y": {"n": {"command": "c"}}}})
        out = connect._surgical_json('{\n  "x": {\n    "k": 1\n  }\n}\n', ("x", "y"), "n", {"command": "c"})
        self.assertEqual(json.loads(out), {"x": {"k": 1, "y": {"n": {"command": "c"}}}})
        self.assertEqual(connect._surgical_json('{"x": {}}', ("x", "y"), "n", None), '{"x": {}}')

    def test_server_names_that_need_escaping(self) -> None:
        out = merge_config("cursor", '{"mcpServers": {}}', 'we"ird\\name', STDIO_BARE)
        self.assertEqual(list(json.loads(out)["mcpServers"]), ['we"ird\\name'])
        self.assertEqual(json.loads(merge_config("cursor", out, 'we"ird\\name', None))["mcpServers"], {})

    def test_every_json_output_parses(self) -> None:
        for agent in JSON_AGENTS:
            for kind, server in SERVERS.items():
                with self.subTest(agent=agent, kind=kind):
                    for text in (None, json_fixture(agent)):
                        out = merge_config(agent, text, "parallels", server)
                        json.loads(out)  # strict: the inputs were strict JSON
                        json.loads(merge_config(agent, out, "parallels", None))


# ---------------------------------------------------------------------------------------------------------
# JSONC fuzzing: random documents in random styles, checked against an independent parser
# ---------------------------------------------------------------------------------------------------------


class _DocGen:
    WORDS = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota", "kappa"]
    STRINGS = ["plain", "http://example.com/a//b", "a // b", "/* not a comment */", 'say "hi"', "back\\slash", "ü ñ 日本", "{[,]}", "", "x,y", "tab\there"]

    def __init__(self, rng: random.Random, *, comments: bool, trailing: bool, inline: bool, unit: str, nl: str) -> None:
        self.rng, self.use_comments, self.trailing, self.inline, self.unit, self.nl = rng, comments, trailing, inline, unit, nl
        self.emitted: list[tuple[str, str]] = []  # (comment text, kind)
        self.counter = 0

    def comment_text(self, kind: str) -> str:
        self.counter += 1
        words = " ".join(self.rng.choices(self.WORDS, k=self.rng.randint(1, 4)))
        extra = self.rng.choice(["", ' "quoted"', " {braces} [x],", " // nested", " ,", " http://x"])
        text = f"c{self.counter}: {words}{extra}"
        self.emitted.append((text, kind))
        return text

    def scalar(self):
        r = self.rng.random()
        if r < 0.45:
            return self.rng.choice(self.STRINGS)
        if r < 0.6:
            return self.rng.randint(-5, 1000)
        if r < 0.7:
            return self.rng.choice([0.5, 1.25, -3.5])
        if r < 0.85:
            return self.rng.choice([True, False])
        return None

    def value(self, depth: int):
        r = self.rng.random()
        if depth >= 3 or r < 0.5:
            return self.scalar()
        if r < 0.75:
            return [self.value(depth + 1) for _ in range(self.rng.randint(0, 3))]
        return {f"k{self.rng.randint(0, 99)}{self.rng.choice(self.WORDS)}": self.value(depth + 1) for _ in range(self.rng.randint(0, 3))}

    def emit(self, value, level: int, comments: bool = True) -> str:
        if isinstance(value, dict):
            return self.emit_object(value, level, comments)
        if isinstance(value, list):
            if not value:
                return "[]"
            simple = all(not isinstance(v, (dict, list)) for v in value)
            if simple and (self.inline or self.rng.random() < 0.3):
                return json.dumps(value, ensure_ascii=False)
            pad = self.unit * (level + 1)
            items = [pad + self.emit(v, level + 1, comments) for v in value]
            comma = "," if self.trailing and self.rng.random() < 0.3 else ""
            return "[" + self.nl + ("," + self.nl).join(items) + comma + self.nl + self.unit * level + "]"
        return json.dumps(value, ensure_ascii=False)

    def emit_object(self, obj: dict, level: int, comments: bool, target: str | None = None) -> str:
        if not obj:
            if comments and self.use_comments and self.rng.random() < 0.3:
                return "{ /* " + self.comment_text("empty") + " */ }"
            return "{}"
        simple = all(not isinstance(v, (dict, list)) for v in obj.values())
        if self.inline and simple and level > 0 and self.rng.random() < 0.5:
            return json.dumps(obj, ensure_ascii=False)
        lines = ["{"]
        items = list(obj.items())
        pad = self.unit * (level + 1)
        for index, (key, value) in enumerate(items):
            is_target = key == target
            allow = comments and self.use_comments and not is_target
            if allow and self.rng.random() < 0.25:
                lines.append(pad + "// " + self.comment_text("before"))
            prefix = ""
            if allow and self.rng.random() < 0.12:
                prefix = "/* " + self.comment_text("inline") + " */ "
            body = self.emit(value, level + 1, comments and not is_target)
            last = index == len(items) - 1
            comma = "," if (not last or (self.trailing and self.rng.random() < 0.6)) else ""
            trail = ""
            if comments and self.use_comments and self.rng.random() < 0.2:
                trail = " // " + self.comment_text("trail-target" if is_target else "trail")
            lines.append(f"{pad}{prefix}{json.dumps(key, ensure_ascii=False)}: {body}{comma}{trail}")
        if comments and self.use_comments and self.rng.random() < 0.15:
            lines.append(pad + "// " + self.comment_text("after"))
        lines.append(self.unit * level + "}")
        return self.nl.join(lines)

    def document(self, root: dict, target: str | None, container: str) -> str:
        head = ""
        if self.use_comments and self.rng.random() < 0.5:
            head = "// " + self.comment_text("head") + self.nl
        items = list(root.items())
        lines = ["{"]
        pad = self.unit
        for index, (key, value) in enumerate(items):
            if key == container:
                body = self.emit_object(value, 1, True, target)
            else:
                body = self.emit(value, 1)
            last = index == len(items) - 1
            comma = "," if (not last or (self.trailing and self.rng.random() < 0.5)) else ""
            lines.append(f"{pad}{json.dumps(key, ensure_ascii=False)}: {body}{comma}")
        lines.append("}")
        return head + self.nl.join(lines) + (self.nl if self.rng.random() < 0.7 else "")


class JsoncFuzzTests(unittest.TestCase):
    def test_random_documents(self) -> None:
        rng = random.Random(20261011)
        path = ("mcpServers",)
        checked = 0
        for iteration in range(600):
            style = dict(
                comments=rng.random() < 0.7,
                trailing=rng.random() < 0.4,
                inline=rng.random() < 0.4,
                unit=rng.choice(["  ", "    ", "\t", " "]),
                nl=rng.choice(["\n", "\n", "\r\n"]),
            )
            gen = _DocGen(rng, **style)
            servers = {f"s{i}": {"command": f"c{i}", "args": [f"a{i}"]} for i in range(rng.randint(0, 3))}
            name = rng.choice(["parallels", *servers])
            root: dict = {f"top{i}": gen.value(0) for i in range(rng.randint(0, 3))}
            if rng.random() < 0.85:
                position = rng.randint(0, len(root))
                items = list(root.items())
                items.insert(position, ("mcpServers", servers))
                root = dict(items)
            text = gen.document(root, name, "mcpServers")
            try:
                before = json.loads(strip_jsonc(text))
            except ValueError as exc:  # a generator bug, not a product bug
                self.fail(f"generator produced invalid JSONC ({exc}):\n{text}")
            self.assertEqual(before, root, "generator and oracle disagree")
            entry = {"command": "/new", "args": [f"x{iteration}"], "env": {"K": "V"}} if rng.random() < 0.8 else {"url": "http://h/mcp", "headers": {"A": "b"}}
            remove = rng.random() < 0.4
            result = connect._surgical_json(text, path, name, None if remove else entry)
            expected = copy.deepcopy(root)
            if remove:
                if "mcpServers" in expected:
                    expected["mcpServers"].pop(name, None)
            else:
                expected.setdefault("mcpServers", {})[name] = entry
            try:
                actual = json.loads(strip_jsonc(result))
            except ValueError as exc:
                self.fail(f"invalid output ({exc}) for {'remove' if remove else 'set'} {name}:\n--- input\n{text}\n--- output\n{result}")
            self.assertEqual(actual, expected, f"wrong result for {'remove' if remove else 'set'} {name}:\n--- input\n{text}\n--- output\n{result}")
            if "mcpServers" in actual and not remove or ("mcpServers" in root):
                # key order of everything that existed is preserved
                if "mcpServers" in root and "mcpServers" in actual:
                    kept = [k for k in root["mcpServers"] if k != name or not remove]
                    self.assertEqual([k for k in actual["mcpServers"] if k in root["mcpServers"]], kept)
            self.assertEqual(list(k for k in actual if k in root), list(root))
            for comment, kind in gen.emitted:
                if remove and kind == "trail-target":
                    continue  # the member's own trailing comment goes with it
                if not remove and kind == "trail-target":
                    pass  # replacing the value keeps the comment after the comma
                self.assertIn(comment, result, f"lost comment {comment!r} ({kind}):\n--- input\n{text}\n--- output\n{result}")
            checked += 1
        self.assertEqual(checked, 600)

    def test_set_then_remove_restores_pretty_documents(self) -> None:
        rng = random.Random(7)
        for iteration in range(200):
            gen = _DocGen(rng, comments=rng.random() < 0.6, trailing=rng.random() < 0.3, inline=False, unit=rng.choice(["  ", "    ", "\t"]), nl=rng.choice(["\n", "\r\n"]))
            servers = {f"s{i}": {"command": f"c{i}"} for i in range(rng.randint(1, 3))}
            root = {"a": gen.value(0), "mcpServers": servers, "z": gen.value(0)}
            text = gen.document(root, None, "mcpServers")
            added = connect._surgical_json(text, ("mcpServers",), "parallels", {"command": "x", "args": ["1"]})
            self.assertEqual(connect._surgical_json(added, ("mcpServers",), "parallels", None), text, added)


# ---------------------------------------------------------------------------------------------------------
# TOML merging
# ---------------------------------------------------------------------------------------------------------


class TomlMergeTests(unittest.TestCase):
    def test_add_into_empty(self) -> None:
        for agent in TOML_AGENTS:
            for text in (None, "", "\n  \n"):
                with self.subTest(agent=agent, text=text):
                    self.assertEqual(
                        merge_config(agent, text, "parallels", STDIO),
                        '[mcp_servers.parallels]\ncommand = "/opt/pp/parallels-pro-mcp"\nargs = ["--serve", "--flag"]\n\n[mcp_servers.parallels.env]\nPP_TOKEN = "s3cret"\n',
                    )
        self.assertEqual(
            merge_config("codex", None, "parallels", HTTP),
            '[mcp_servers.parallels]\nurl = "http://10.211.55.2:7865/mcp"\n\n[mcp_servers.parallels.http_headers]\nAuthorization = "Bearer tok-123"\n',
        )
        self.assertEqual(
            merge_config("grok", None, "parallels", HTTP),
            '[mcp_servers.parallels]\nurl = "http://10.211.55.2:7865/mcp"\n\n[mcp_servers.parallels.headers]\nAuthorization = "Bearer tok-123"\n',
        )
        self.assertEqual(merge_config("codex", None, "parallels", STDIO_BARE), '[mcp_servers.parallels]\ncommand = "/opt/pp/parallels-pro-mcp"\n')

    def test_remove_from_empty_is_empty(self) -> None:
        for agent in TOML_AGENTS:
            self.assertEqual(merge_config(agent, None, "parallels", None), "")
            self.assertEqual(merge_config(agent, "", "parallels", None), "")

    def test_add_to_a_config_with_other_servers_and_settings(self) -> None:
        for agent in TOML_AGENTS:
            for kind, server in SERVERS.items():
                with self.subTest(agent=agent, kind=kind):
                    added = merge_config(agent, TOML_FIXTURE, "parallels", server)
                    self.assertTrue(added.startswith(TOML_FIXTURE + "\n[mcp_servers.parallels]\n"))
                    self.assertEqual(added[len(TOML_FIXTURE) + 1 :], merge_config(agent, None, "parallels", server))
                    self.assertEqual(merge_config(agent, added, "parallels", None), TOML_FIXTURE)
                    self.assertEqual(merge_config(agent, added, "parallels", server), added)
                    if tomllib:
                        before, after = tomllib.loads(TOML_FIXTURE), tomllib.loads(added)
                        self.assertEqual(after["mcp_servers"]["other"], before["mcp_servers"]["other"])
                        self.assertEqual(after["projects"], before["projects"])
                        self.assertEqual({k: v for k, v in after.items() if k != "mcp_servers"}, {k: v for k, v in before.items() if k != "mcp_servers"})
                        self.assertEqual(after["mcp_servers"]["parallels"], render_entry(agent, server))

    def test_update_replaces_the_table_and_its_sub_tables_in_place(self) -> None:
        old = (
            '[mcp_servers.parallels]\ncommand = "old"\nargs = ["--old"]\nstartup_timeout_sec = 120\n\n'
            '[mcp_servers.parallels.env]\nOLD = "1"\nTOKEN = "x"\n'
        )
        text = TOML_FIXTURE.replace("[projects", old + "\n[projects")
        for agent in TOML_AGENTS:
            with self.subTest(agent=agent):
                out = merge_config(agent, text, "parallels", STDIO)
                new_block = merge_config(agent, None, "parallels", STDIO)
                self.assertEqual(out, text.replace(old, new_block))
                self.assertNotIn("OLD", out)
                self.assertNotIn("startup_timeout_sec", out)
                self.assertTrue(out.index("[mcp_servers.parallels]") > out.index("[mcp_servers.other.env]"))
                self.assertTrue(out.index("[projects") > out.index("[mcp_servers.parallels.env]"))
                self.assertEqual(merge_config(agent, out, "parallels", None), TOML_FIXTURE)

    def test_sub_tables_in_other_places_are_replaced_too(self) -> None:
        text = (
            '[mcp_servers.parallels]\ncommand = "old"\n\n[other]\nx = 1\n\n'
            '[mcp_servers.parallels.env]\nK = "V"\n\n[mcp_servers.keep]\ncommand = "k"\n'
        )
        out = merge_config("codex", text, "parallels", STDIO_BARE)
        self.assertEqual(out, '[mcp_servers.parallels]\ncommand = "/opt/pp/parallels-pro-mcp"\n\n[other]\nx = 1\n\n[mcp_servers.keep]\ncommand = "k"\n')
        self.assertEqual(merge_config("codex", text, "parallels", None), '[other]\nx = 1\n\n[mcp_servers.keep]\ncommand = "k"\n')

    def test_similar_names_are_not_confused(self) -> None:
        text = '[mcp_servers.parallels-two]\ncommand = "a"\n\n[mcp_servers.parallels2.env]\nK = "V"\n\n[mcp_servers.xparallels]\ncommand = "b"\n'
        out = merge_config("codex", text, "parallels", STDIO_BARE)
        self.assertTrue(out.startswith(text))
        self.assertEqual(merge_config("codex", text, "parallels", None), text)

    def test_other_spellings_of_the_same_header(self) -> None:
        for header in ('[mcp_servers."parallels"]', "[mcp_servers.'parallels']", "[ mcp_servers . parallels ]", '["mcp_servers"."parallels"] # note', '[mcp_servers.parallels]   '):
            with self.subTest(header=header):
                text = f'model = "x"\n\n{header}\ncommand = "old"\n\n[mcp_servers.parallels.env]\nA = "1"\n'
                out = merge_config("codex", text, "parallels", STDIO_BARE)
                self.assertEqual(out, 'model = "x"\n\n[mcp_servers.parallels]\ncommand = "/opt/pp/parallels-pro-mcp"\n')
                self.assertEqual(merge_config("codex", text, "parallels", None), 'model = "x"\n')

    def test_header_lookalikes_inside_values_are_ignored(self) -> None:
        text = '''\
[tool]
matrix = [
  [1, 2],
  [3, 4],
]
note = """
[mcp_servers.parallels]
this is only text
"""
literal = \'\'\'
[mcp_servers.parallels]
\'\'\'
inline = { a = "[mcp_servers.parallels]", b = [1, 2] }
args = [
    "a",
    "[mcp_servers.parallels]", # [mcp_servers.parallels]
    ["nested"],
]
date = 1979-05-27 07:32:00Z

[mcp_servers.other]
command = "x"
'''
        for agent in TOML_AGENTS:
            with self.subTest(agent=agent):
                added = merge_config(agent, text, "parallels", STDIO_BARE)
                self.assertTrue(added.startswith(text))
                self.assertEqual(added[len(text) + 1 :], merge_config(agent, None, "parallels", STDIO_BARE))
                self.assertEqual(merge_config(agent, text, "parallels", None), text)
                if tomllib:
                    data = tomllib.loads(added)
                    self.assertEqual(data["tool"]["matrix"], [[1, 2], [3, 4]])
                    self.assertEqual(data["tool"]["note"], "[mcp_servers.parallels]\nthis is only text\n")
                    self.assertEqual(list(data["mcp_servers"]), ["other", "parallels"])

    def test_comments_around_the_table_are_left_alone(self) -> None:
        text = '# top\n[a]\nx = 1\n\n# about parallels\n[mcp_servers.parallels]\ncommand = "x"\n# trailing note\n\n# about b\n[b]\ny = 2\n'
        out = merge_config("codex", text, "parallels", None)
        self.assertEqual(out, '# top\n[a]\nx = 1\n\n# about parallels\n# trailing note\n\n# about b\n[b]\ny = 2\n')
        out = merge_config("codex", text, "parallels", STDIO_BARE)
        self.assertIn("# about parallels\n[mcp_servers.parallels]\ncommand = \"/opt/pp/parallels-pro-mcp\"\n# trailing note\n\n# about b\n[b]", out)

    def test_blank_line_hygiene_when_removing(self) -> None:
        block = '[mcp_servers.parallels]\ncommand = "x"\n'
        cases = {
            "middle": ('[a]\nx = 1\n\n' + block + '\n[b]\ny = 2\n', '[a]\nx = 1\n\n[b]\ny = 2\n'),
            "end": ('[a]\nx = 1\n\n' + block, '[a]\nx = 1\n'),
            "start": (block + '\n[b]\ny = 2\n', '[b]\ny = 2\n'),
            "only": (block, ""),
            "tight": ('[a]\nx = 1\n' + block + '[b]\ny = 2\n', '[a]\nx = 1\n[b]\ny = 2\n'),
        }
        for label, (text, expected) in cases.items():
            with self.subTest(case=label):
                self.assertEqual(merge_config("codex", text, "parallels", None), expected)

    def test_crlf_files_stay_crlf(self) -> None:
        text = TOML_FIXTURE.replace("\n", "\r\n")
        added = merge_config("codex", text, "parallels", STDIO)
        self.assertNotRegex(added, r"(?<!\r)\n")
        self.assertEqual(merge_config("codex", added, "parallels", None), text)
        replaced = merge_config("codex", added, "parallels", HTTP)
        self.assertNotRegex(replaced, r"(?<!\r)\n")
        self.assertEqual(merge_config("codex", replaced, "parallels", None), text)

    def test_file_without_a_final_newline(self) -> None:
        out = merge_config("codex", 'model = "x"', "parallels", STDIO_BARE)
        self.assertEqual(out, 'model = "x"\n\n[mcp_servers.parallels]\ncommand = "/opt/pp/parallels-pro-mcp"\n')

    def test_values_are_escaped(self) -> None:
        server = StdioServer("C:\\Program Files\\pp\\x.exe", ['say "hi"', "tab\there", "new\nline", "é日本", "\x01"], {"A_B": "x=y", "K": '"q"\\'})
        for agent in TOML_AGENTS:
            with self.subTest(agent=agent):
                out = merge_config(agent, None, "parallels", server)
                if tomllib:
                    parsed = tomllib.loads(out)["mcp_servers"]["parallels"]
                    self.assertEqual(parsed["command"], server.command)
                    self.assertEqual(parsed["args"], server.args)
                    self.assertEqual(parsed["env"], server.env)
                self.assertIn('A_B = "x=y"', out)
                self.assertEqual(merge_config(agent, out, "parallels", None), "")
        # header names may need quoting ("." and "+" are legal in HTTP header names but not in bare TOML keys)
        http = HttpServer("http://h/mcp", {"X.Weird+Header": "v", "Authorization": "Bearer t"})
        out = merge_config("codex", None, "parallels", http)
        self.assertIn('"X.Weird+Header" = "v"', out)
        if tomllib:
            self.assertEqual(tomllib.loads(out)["mcp_servers"]["parallels"]["http_headers"], http.headers)

    def test_unusual_server_names_are_quoted(self) -> None:
        out = merge_config("codex", None, "Figma Desktop", STDIO_BARE)  # merge_config itself accepts any non-empty name
        self.assertTrue(out.startswith('[mcp_servers."Figma Desktop"]\n'))
        self.assertEqual(merge_config("codex", out, "Figma Desktop", None), "")
        if tomllib:
            self.assertEqual(list(tomllib.loads(out)["mcp_servers"]), ["Figma Desktop"])

    def test_layouts_we_cannot_edit_safely_raise(self) -> None:
        for label, text in {
            "dotted keys under [mcp_servers]": '[mcp_servers]\nparallels.command = "x"\n',
            "inline table under [mcp_servers]": '[mcp_servers]\nparallels = { command = "x" }\n',
            "dotted keys at the root": 'mcp_servers.parallels.command = "x"\n',
            "inline mcp_servers": 'mcp_servers = { parallels = { command = "x" } }\n',
            "array of tables": '[[mcp_servers.parallels]]\ncommand = "x"\n',
        }.items():
            for server in (STDIO, None):
                with self.subTest(case=label, remove=server is None):
                    with self.assertRaises(ConfigError):
                        merge_config("codex", text, "parallels", server)
        # the same shapes for *other* servers are fine
        ok = '[mcp_servers]\nother = { command = "x" }\n'
        out = merge_config("codex", ok, "parallels", STDIO_BARE)
        self.assertTrue(out.startswith(ok))
        if tomllib:
            self.assertEqual(sorted(tomllib.loads(out)["mcp_servers"]), ["other", "parallels"])

    def test_unsupported_layouts_still_count_as_present(self) -> None:
        text = '[mcp_servers]\nparallels.command = "x"\n'
        self.assertTrue(connect._has_entry_toml(connect._IMPLS["codex"], text, "parallels"))
        self.assertFalse(connect._has_entry_toml(connect._IMPLS["codex"], text, "other"))
        # so removing it is an explicit refusal, not a silent "nothing to do"
        with self.assertRaises(ConfigError):
            plan_disconnect("codex", "parallels", os_family="macos", home="/h", existing_text=text, prefer_cli=False, cli_available=False)

    def test_malformed_toml_raises(self) -> None:
        for text in ('[mcp_servers.other\ncommand = "x"\n', 'command = "unterminated\n', "= 5\n", 'a = [1, 2\n', 'a = """never closed\n'):
            with self.subTest(text=text):
                with self.assertRaises(ConfigError):
                    merge_config("codex", text, "parallels", STDIO_BARE)

    def test_a_config_like_the_real_codex_one(self) -> None:
        text = '''\
model = "gpt-5.5"
[marketplaces.openai-bundled]
source = "/Applications/ChatGPT.app/Contents/Resources/plugins/openai-bundled"

[plugins."browser@openai-bundled"]
enabled = true

[features]
apps = true

[mcp_servers.node_repl]
args = []
command = "/Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node_repl"
startup_timeout_sec = 120

[mcp_servers.node_repl.env]
NODE_REPL_NODE_PATH = "/Applications/ChatGPT.app/Contents/Resources/node"
CODEX_HOME = "/Users/dev/.codex"

[mcp_servers.computer-use]
command = "./Codex Computer Use.app/Contents/SharedSupport/SkyComputerUseClient.app/Contents/MacOS/SkyComputerUseClient"
args = ["mcp"]
cwd = "."
enabled = false

[desktop]
confirm_exit = false

[projects."/Users/dev/Documents"]
trust_level = "trusted"

[tui]
screen_reader_detection_done = true
'''
        added = merge_config("codex", text, "parallels", STDIO)
        self.assertTrue(added.startswith(text))
        self.assertEqual(merge_config("codex", added, "parallels", None), text)
        if tomllib:
            self.assertEqual(
                list(tomllib.loads(added)["mcp_servers"]), ["node_repl", "computer-use", "parallels"]
            )

    def test_every_toml_output_parses(self) -> None:
        if tomllib is None:
            self.skipTest("tomllib needs Python 3.11+")
        for agent in TOML_AGENTS:
            for kind, server in SERVERS.items():
                for text in (None, TOML_FIXTURE, TOML_FIXTURE.replace("\n", "\r\n")):
                    with self.subTest(agent=agent, kind=kind):
                        out = merge_config(agent, text, "parallels", server)
                        self.assertEqual(tomllib.loads(out)["mcp_servers"]["parallels"], render_entry(agent, server))
                        tomllib.loads(merge_config(agent, out, "parallels", None) or "")


class _TomlGen:
    """Random but valid TOML: tricky strings, multi-line values, header look-alikes, odd spellings, CRLF."""

    STRINGS = ["plain", "a [b] c", "[mcp_servers.parallels]", "# not a comment", 'say "hi"', "back\\slash", "ü 日本", "x = 1", "[[tbl]]", ""]
    WORDS = ["alpha", "beta", "gamma", "delta", "model", "theme", "tui", "projects"]

    def __init__(self, rng: random.Random, crlf: bool) -> None:
        self.rng, self.crlf, self.n = rng, crlf, 0

    def nl(self) -> str:
        return "\r\n" if self.crlf else "\n"

    def comment(self) -> str:
        self.n += 1
        return f'# c{self.n} {self.rng.choice(self.WORDS)} [x] {{y}} "z"'

    def key(self, name: str) -> str:
        r = self.rng.random()
        if r < 0.6:
            return name
        return f"'{name}'" if r < 0.8 else json.dumps(name)

    def string(self) -> str:
        text, r = self.rng.choice(self.STRINGS), self.rng.random()
        if r < 0.5:
            return json.dumps(text, ensure_ascii=False)
        if r < 0.65 and "'" not in text:
            return f"'{text}'"
        if r < 0.85:
            return '"""' + self.nl() + text + self.nl() + "[mcp_servers.parallels]" + self.nl() + "# nope" + self.nl() + '"""'
        return "'''" + self.nl() + text + self.nl() + "[[x]]" + self.nl() + "'''"

    def scalar(self) -> str:
        return self.rng.choice(
            [
                self.string,
                lambda: str(self.rng.randint(-9, 99999)),
                lambda: self.rng.choice(["3.14", "nan", "inf", "-0.5", "1e6"]),
                lambda: self.rng.choice(["true", "false"]),
                lambda: self.rng.choice(["1979-05-27T07:32:00Z", "1979-05-27 07:32:00", "07:32:00", "1979-05-27"]),
            ]
        )()

    def array(self, depth: int = 0) -> str:
        items = [self.array(depth + 1) if depth < 2 and self.rng.random() < 0.2 else self.scalar() for _ in range(self.rng.randint(0, 4))]
        if not items:
            return "[]"
        if self.rng.random() < 0.4:
            return "[" + ", ".join(items) + "]"
        lines = [
            "  " + item + ("," if i < len(items) - 1 or self.rng.random() < 0.6 else "") + (" " + self.comment() if self.rng.random() < 0.3 else "")
            for i, item in enumerate(items)
        ]
        return "[" + self.nl() + self.nl().join(lines) + self.nl() + "]"

    def value(self) -> str:
        r = self.rng.random()
        return self.scalar() if r < 0.5 else self.array() if r < 0.8 else '{ a = 1, b = "x", c = [1, 2] }'

    def pairs(self, count: int) -> list[str]:
        lines, used = [], set()
        for _ in range(count):
            name = self.rng.choice(self.WORDS) + str(self.rng.randint(0, 9))
            if name in used:
                continue
            used.add(name)
            if self.rng.random() < 0.15:
                lines.append(self.comment())
            lines.append(f"{self.key(name)} = {self.value()}" + (" " + self.comment() if self.rng.random() < 0.2 else ""))
        return lines

    def header(self, *parts: str) -> str:
        text = ".".join(self.key(p) for p in parts)
        pad = " " if self.rng.random() < 0.1 else ""
        return f"[{pad}{text}{pad}]" + (" " + self.comment() if self.rng.random() < 0.15 else "")

    def document(self, ours: bool) -> str:
        tables: list[list[str]] = []
        used: set[str] = set()
        for _ in range(self.rng.randint(0, 5)):
            name = self.rng.choice(self.WORDS) + str(self.rng.randint(0, 4))
            if name not in used:
                used.add(name)
                tables.append([self.header(name), *self.pairs(self.rng.randint(0, 3))])
        for other in ("other", "parallels2", "xparallels"):
            if self.rng.random() < 0.5:
                tables.append([self.header("mcp_servers", other), 'command = "x"', 'args = ["a", "[mcp_servers.parallels]"]'])
                if self.rng.random() < 0.5:
                    tables.append([self.header("mcp_servers", other, "env"), 'K = "V"'])
        if ours:
            tables.append([self.header("mcp_servers", "parallels"), 'command = "old"', 'args = ["--old"]', *self.pairs(self.rng.randint(0, 2))])
            if self.rng.random() < 0.7:
                tables.append([self.header("mcp_servers", "parallels", "env"), 'OLD = "1"'])
        self.rng.shuffle(tables)
        out = self.pairs(self.rng.randint(0, 3))
        for table in tables:
            if self.rng.random() < 0.5:
                out.append("")
            if self.rng.random() < 0.25:
                out.append(self.comment())
            out.extend(table)
        return self.nl().join(out) + (self.nl() if self.rng.random() < 0.8 else "")


def content_lines(text: str) -> list[str]:
    return [line.strip() for line in text.replace("\r\n", "\n").split("\n") if line.strip()]


@unittest.skipIf(tomllib is None, "tomllib needs Python 3.11+")
class TomlFuzzTests(unittest.TestCase):
    """tomllib is the oracle.  Every document is run twice: with the module's own tomllib cross-check on (as on 3.11+)
    and with it off (as on 3.10), so the hand-written scanner is judged on its own."""

    def test_random_documents(self) -> None:
        rng = random.Random(20261011)
        servers = [STDIO, STDIO_BARE, HTTP, HTTP_BARE]
        documents = operations = 0
        for iteration in range(250):
            gen = _TomlGen(rng, crlf=rng.random() < 0.25)
            ours = rng.random() < 0.6
            text = gen.document(ours=ours)
            try:
                before = tomllib.loads(text)
            except tomllib.TOMLDecodeError:
                continue  # the generator occasionally produces something invalid; only valid inputs are interesting
            documents += 1
            for agent in TOML_AGENTS:
                server = None if rng.random() < 0.3 else rng.choice(servers)
                for cross_check in (True, False):
                    with mock.patch.object(connect, "_tomllib", tomllib if cross_check else None):
                        after = merge_config(agent, text, "parallels", server)
                    expected = copy.deepcopy(before)
                    expected.setdefault("mcp_servers", {})
                    if server is None:
                        expected["mcp_servers"].pop("parallels", None)
                    else:
                        expected["mcp_servers"]["parallels"] = render_entry(agent, server)
                    parsed = tomllib.loads(after)
                    for data in (parsed, expected):
                        if data.get("mcp_servers") == {}:
                            del data["mcp_servers"]
                    self.assertTrue(connect._same(parsed, expected), f"{agent} cross_check={cross_check}\n--- in\n{text}\n--- out\n{after}")
                    # everything that is not ours survives, line for line (blank lines may move)
                    self.assertEqual(
                        content_lines(merge_config(agent, text, "parallels", None)),
                        content_lines(merge_config(agent, after, "parallels", None)),
                        f"other content changed ({agent})\n--- in\n{text}\n--- out\n{after}",
                    )
                    operations += 1
                if server is not None:
                    self.assertEqual(merge_config(agent, after, "parallels", server), after, "re-adding must be a no-op")
                    if not ours and text.strip():
                        back = merge_config(agent, after, "parallels", None)
                        self.assertEqual(back, text if text.endswith("\n") else text + gen.nl())
        self.assertGreater(documents, 150)
        self.assertGreater(operations, 500)


# ---------------------------------------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------------------------------------


def make_plan(agent, server, *, existing=None, cli=False, os_family="macos", home="/Users/dev", name="parallels", **kwargs):
    return plan_connect(
        agent, name, server, os_family=os_family, home=home, existing_text=existing, prefer_cli=cli, cli_available=cli, **kwargs
    )


class PlanConnectTests(unittest.TestCase):
    def test_agents_without_a_cli_always_use_edits(self) -> None:
        for agent in AGENTS:
            if agent in CLI_AGENTS:
                continue
            with self.subTest(agent=agent):
                plan = make_plan(agent, STDIO, cli=True)
                self.assertEqual(plan.commands, [])
                self.assertEqual([e.path for e in plan.edits], [config_path(agent, "macos", "/Users/dev")])
                self.assertEqual(plan.edits[0].content, merge_config(agent, None, "parallels", STDIO))
                self.assertEqual((plan.agent, plan.server_name, plan.action), (agent, "parallels", "connect"))
                self.assertIn(AGENTS[agent].name, plan.summary)

    def test_cli_is_used_only_when_preferred_and_available(self) -> None:
        for agent in CLI_AGENTS:
            server = STDIO
            for prefer, available, expect_cli in ((True, True, True), (True, False, False), (False, True, False), (False, False, False)):
                with self.subTest(agent=agent, prefer=prefer, available=available):
                    plan = plan_connect(
                        agent, "parallels", server, os_family="macos", home="/Users/dev", existing_text=None, prefer_cli=prefer, cli_available=available
                    )
                    self.assertEqual(bool(plan.commands), expect_cli)
                    self.assertEqual(len(plan.edits), 1)  # the file edit is always there as the fallback
                    if expect_cli:
                        self.assertEqual(plan.commands[0].argv[0], AGENTS[agent].cli)

    def test_claude_code_commands(self) -> None:
        plan = make_plan("claude-code", STDIO, cli=True)
        self.assertEqual(
            [c.argv for c in plan.commands],
            [["claude", "mcp", "add", "--env", "PP_TOKEN=s3cret", "--transport", "stdio", "--scope", "user", "parallels", "--", "/opt/pp/parallels-pro-mcp", "--serve", "--flag"]],
        )
        plan = make_plan("claude-code", STDIO_BARE, cli=True)
        self.assertEqual(
            plan.commands[0].argv,
            ["claude", "mcp", "add", "--transport", "stdio", "--scope", "user", "parallels", "--", "/opt/pp/parallels-pro-mcp"],
        )
        plan = make_plan("claude-code", HTTP, cli=True)
        self.assertEqual(
            plan.commands[0].argv,
            ["claude", "mcp", "add", "--transport", "http", "--scope", "user", "parallels", HTTP.url, "--header", "Authorization: Bearer tok-123"],
        )
        two = HttpServer("https://h/mcp", {"A": "1", "B": "2"})
        self.assertEqual(make_plan("claude-code", two, cli=True).commands[0].argv[-4:], ["--header", "A: 1", "--header", "B: 2"])

    def test_claude_code_removes_before_adding_only_when_present(self) -> None:
        present = json.dumps({"mcpServers": {"parallels": {"type": "stdio", "command": "old", "args": [], "env": {}}}})
        plan = make_plan("claude-code", STDIO, existing=present, cli=True)
        self.assertEqual([c.argv[:4] for c in plan.commands], [["claude", "mcp", "remove", "--scope"], ["claude", "mcp", "add", "--env"]])
        self.assertEqual(plan.commands[0].argv, ["claude", "mcp", "remove", "--scope", "user", "parallels"])
        absent = json.dumps({"mcpServers": {"other": {"command": "x"}}})
        self.assertEqual(len(make_plan("claude-code", STDIO, existing=absent, cli=True).commands), 1)
        # no CLI: no commands, just the merged file
        plan = make_plan("claude-code", STDIO, existing=present, cli=False)
        self.assertEqual(plan.commands, [])
        self.assertEqual(json.loads(plan.edits[0].content)["mcpServers"]["parallels"], render_entry("claude-code", STDIO))

    def test_codex_commands_and_http_fallback_to_the_file(self) -> None:
        plan = make_plan("codex", STDIO, cli=True)
        self.assertEqual(
            plan.commands[0].argv,
            ["codex", "mcp", "add", "parallels", "--env", "PP_TOKEN=s3cret", "--", "/opt/pp/parallels-pro-mcp", "--serve", "--flag"],
        )
        plan = make_plan("codex", HTTP, cli=True)  # `codex mcp add` cannot set a static Authorization header
        self.assertEqual(plan.commands, [])
        self.assertIn("http_headers", plan.edits[0].content)
        self.assertIn("updating", plan.summary)

    def test_other_cli_commands(self) -> None:
        expectations = {
            ("gemini", "stdio"): ["gemini", "mcp", "add", "--scope", "user", "-e", "PP_TOKEN=s3cret", "parallels", "/opt/pp/parallels-pro-mcp", "--", "--serve", "--flag"],
            ("gemini", "http"): ["gemini", "mcp", "add", "--scope", "user", "--transport", "http", "-H", "Authorization: Bearer tok-123", "parallels", HTTP.url],
            ("antigravity", "stdio"): ["agy", "mcp", "add", "--env", "PP_TOKEN=s3cret", "parallels", "--", "/opt/pp/parallels-pro-mcp", "--serve", "--flag"],
            ("antigravity", "http"): ["agy", "mcp", "add", "--header", "Authorization: Bearer tok-123", "parallels", HTTP.url],
            ("grok", "stdio"): ["grok", "mcp", "add", "--scope", "user", "parallels", "-e", "PP_TOKEN=s3cret", "--", "/opt/pp/parallels-pro-mcp", "--serve", "--flag"],
            ("grok", "http"): ["grok", "mcp", "add", "--scope", "user", "--transport", "http", "parallels", HTTP.url, "--header", "Authorization: Bearer tok-123"],
            ("copilot", "stdio"): ["copilot", "mcp", "add", "--env", "PP_TOKEN=s3cret", "parallels", "--", "/opt/pp/parallels-pro-mcp", "--serve", "--flag"],
            ("copilot", "http"): ["copilot", "mcp", "add", "--transport", "http", "--header", "Authorization: Bearer tok-123", "parallels", HTTP.url],
        }
        for (agent, kind), argv in expectations.items():
            with self.subTest(agent=agent, kind=kind):
                plan = make_plan(agent, STDIO if kind == "stdio" else HTTP, cli=True)
                self.assertEqual([c.argv for c in plan.commands], [argv])
        # gemini without args has no `--`
        self.assertEqual(make_plan("gemini", STDIO_BARE, cli=True).commands[0].argv, ["gemini", "mcp", "add", "--scope", "user", "parallels", "/opt/pp/parallels-pro-mcp"])

    def test_cli_that_refuses_to_overwrite_gets_a_remove_first(self) -> None:
        existing = json.dumps({"mcpServers": {"parallels": {"type": "local", "command": "old", "args": [], "tools": ["*"]}}})
        plan = make_plan("copilot", STDIO, existing=existing, cli=True)
        self.assertEqual(plan.commands[0].argv, ["copilot", "mcp", "remove", "parallels"])
        self.assertEqual(plan.commands[1].argv[:3], ["copilot", "mcp", "add"])
        # CLIs that replace on add (codex, agy, grok, gemini) need no remove
        for agent, existing_text in (
            ("antigravity", existing),
            ("gemini", existing),
            ("codex", '[mcp_servers.parallels]\ncommand = "old"\n'),
            ("grok", '[mcp_servers.parallels]\ncommand = "old"\n'),
        ):
            with self.subTest(agent=agent):
                self.assertEqual(len(make_plan(agent, STDIO, existing=existing_text, cli=True).commands), 1)

    def test_windows_guest_plan_is_pure_and_uses_windows_paths(self) -> None:
        home = r"C:\Users\dev"
        with mock.patch("builtins.open", side_effect=AssertionError("touched the filesystem")), mock.patch(
            "os.makedirs", side_effect=AssertionError("touched the filesystem")
        ), mock.patch("os.path.exists", side_effect=AssertionError("touched the filesystem")):
            for agent in AGENTS:
                with self.subTest(agent=agent):
                    plan = plan_connect(agent, "parallels", HTTP, os_family="windows", home=home, existing_text=None, prefer_cli=False, cli_available=False)
                    self.assertEqual(plan.commands, [])
                    (edit,) = plan.edits
                    self.assertEqual(edit.path, ConfigPathTests.WINDOWS[agent])
                    self.assertTrue(edit.path.startswith("C:\\Users\\dev"))
                    self.assertNotIn("/", edit.path)
                    self.assertIn("tok-123", edit.content)
                    self.assertEqual(entry_in_any(agent, edit.content), render_entry(agent, HTTP))

    def test_guest_plan_merges_into_the_existing_guest_file(self) -> None:
        existing = '{\n  "mcpServers": {\n    "other": {"url": "https://x/mcp"}\n  },\n  "theme": "dark"\n}\n'
        plan = make_plan("cursor", HTTP, existing=existing, os_family="windows", home=r"C:\Users\dev")
        data = json.loads(plan.edits[0].content)
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(list(data["mcpServers"]), ["other", "parallels"])
        macos = make_plan("claude-desktop", HTTP, os_family="macos", home="/Users/guest")
        self.assertEqual(macos.edits[0].path, "/Users/guest/Library/Application Support/Claude/claude_desktop_config.json")
        linux = make_plan("vscode", HTTP, os_family="linux", home="/home/guest")
        self.assertEqual(linux.edits[0].path, "/home/guest/.config/Code/User/mcp.json")

    def test_cli_plans_in_a_guest_use_the_same_argv(self) -> None:
        plan = make_plan("claude-code", HTTP, cli=True, os_family="windows", home=r"C:\Users\dev")
        self.assertEqual(plan.commands[0].argv[:3], ["claude", "mcp", "add"])
        self.assertEqual(plan.edits[0].path, r"C:\Users\dev\.claude.json")

    def test_already_configured_is_a_no_op(self) -> None:
        existing = merge_config("cursor", None, "parallels", STDIO)
        plan = make_plan("cursor", STDIO, existing=existing)
        self.assertEqual((plan.commands, plan.edits), ([], []))
        self.assertIn("already", plan.summary)
        existing = merge_config("claude-code", None, "parallels", STDIO)
        plan = make_plan("claude-code", STDIO, existing=existing, cli=True)
        self.assertEqual((plan.commands, plan.edits), ([], []))

    def test_warnings(self) -> None:
        self.assertTrue(any("HTTPS" in w for w in make_plan("kiro", HTTP).warnings))
        self.assertEqual(make_plan("kiro", HttpServer("https://h/mcp")).warnings, [])
        self.assertEqual(make_plan("kiro", HttpServer("http://localhost:7865/mcp")).warnings, [])
        self.assertTrue(any("mcp-remote" in w for w in make_plan("claude-desktop", HTTP).warnings))
        self.assertEqual(make_plan("claude-desktop", STDIO).warnings, [])
        self.assertEqual(make_plan("cursor", HTTP).warnings, [])

    def test_validation_errors(self) -> None:
        for name in ("", "-flag", "has space", "a/b", "x" * 65, "ünï"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    make_plan("cursor", STDIO, name=name)
        with self.assertRaises(ValueError):
            make_plan("cursor", StdioServer("", []))
        with self.assertRaises(ValueError):
            make_plan("nope", STDIO)
        with self.assertRaises(ValueError):
            make_plan("cursor", STDIO, os_family="beos")  # type: ignore[arg-type]

    def test_a_broken_existing_file_is_an_error_not_an_overwrite(self) -> None:
        with self.assertRaises(ConfigError):
            make_plan("cursor", STDIO, existing="{ this is not json")
        with self.assertRaises(ConfigError):
            make_plan("codex", STDIO, existing='[mcp_servers.x\n')

    def test_cli_plan_survives_a_file_we_cannot_merge(self) -> None:
        text = '[mcp_servers]\nparallels.command = "x"\n'
        plan = make_plan("codex", STDIO, existing=text, cli=True)
        self.assertEqual(len(plan.commands), 1)
        self.assertEqual(plan.edits, [])
        self.assertTrue(any("file fallback unavailable" in w for w in plan.warnings))
        with self.assertRaises(ConfigError):
            make_plan("codex", STDIO, existing=text, cli=False)

    def test_summary_describes_the_route(self) -> None:
        self.assertIn("claude mcp add", make_plan("claude-code", STDIO, cli=True).summary)
        self.assertIn("/Users/dev/.cursor/mcp.json", make_plan("cursor", STDIO).summary)


def entry_in_any(agent: str, text: str, name: str = DEFAULT_SERVER_NAME):
    if agent in TOML_AGENTS:
        if tomllib is None:
            return render_entry(agent, HTTP)  # cannot parse here; the TOML tests above cover it
        return tomllib.loads(text)["mcp_servers"].get(name)
    return (load_json(text).get(container_key(agent)) or {}).get(name)


class PlanDisconnectTests(unittest.TestCase):
    def test_edits_only(self) -> None:
        for agent in AGENTS:
            if agent in CLI_AGENTS:
                continue
            with self.subTest(agent=agent):
                text = merge_config(agent, json_fixture(agent) if agent not in TOML_AGENTS else TOML_FIXTURE, "parallels", STDIO)
                plan = plan_disconnect(agent, "parallels", os_family="macos", home="/Users/dev", existing_text=text, prefer_cli=True, cli_available=True)
                self.assertEqual(plan.commands, [])
                self.assertEqual(plan.action, "disconnect")
                self.assertEqual(plan.edits[0].content, merge_config(agent, text, "parallels", None))

    def test_cli_removals(self) -> None:
        expected = {
            "claude-code": ["claude", "mcp", "remove", "--scope", "user", "parallels"],
            "codex": ["codex", "mcp", "remove", "parallels"],
            "gemini": ["gemini", "mcp", "remove", "--scope", "user", "parallels"],
            "antigravity": ["agy", "mcp", "remove", "parallels"],
            "grok": ["grok", "mcp", "remove", "--scope", "user", "parallels"],
            "copilot": ["copilot", "mcp", "remove", "parallels"],
        }
        for agent, argv in expected.items():
            with self.subTest(agent=agent):
                text = merge_config(agent, None, "parallels", STDIO)
                plan = plan_disconnect(agent, "parallels", os_family="macos", home="/Users/dev", existing_text=text, prefer_cli=True, cli_available=True)
                self.assertEqual([c.argv for c in plan.commands], [argv])
                self.assertEqual(len(plan.edits), 1)
                plan = plan_disconnect(agent, "parallels", os_family="macos", home="/Users/dev", existing_text=text, prefer_cli=False, cli_available=True)
                self.assertEqual(plan.commands, [])

    def test_nothing_to_remove(self) -> None:
        for agent in AGENTS:
            for text in (None, "", "{}" if agent not in TOML_AGENTS else "model = 'x'\n"):
                with self.subTest(agent=agent, text=text):
                    plan = plan_disconnect(agent, "parallels", os_family="macos", home="/Users/dev", existing_text=text, prefer_cli=True, cli_available=True)
                    self.assertEqual((plan.commands, plan.edits), ([], []))
                    self.assertIn("nothing to remove", plan.summary)

    def test_windows_guest(self) -> None:
        text = merge_config("cursor", None, "parallels", HTTP)
        plan = plan_disconnect("cursor", "parallels", os_family="windows", home=r"C:\Users\dev", existing_text=text, prefer_cli=False, cli_available=False)
        self.assertEqual(plan.edits[0].path, r"C:\Users\dev\.cursor\mcp.json")
        self.assertEqual(json.loads(plan.edits[0].content), {"mcpServers": {}})

    def test_invalid_names_and_files(self) -> None:
        with self.assertRaises(ValueError):
            plan_disconnect("cursor", "-x", os_family="macos", home="/h", existing_text=None, prefer_cli=False, cli_available=False)
        with self.assertRaises(ConfigError):
            plan_disconnect("cursor", "parallels", os_family="macos", home="/h", existing_text="{ nope", prefer_cli=False, cli_available=False)


# ---------------------------------------------------------------------------------------------------------
# Host: detection, config resolution, apply_plan
# ---------------------------------------------------------------------------------------------------------


def write_fake_cli(directory: Path, name: str, body: str = "") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    log = directory / f"{name}.calls"
    path.write_text(
        "#!/bin/sh\n"
        f'LOG="{log}"\n'
        'printf "%s" "$1" >> "$LOG"; shift\n'
        'for a in "$@"; do printf "\\037%s" "$a" >> "$LOG"; done\n'
        'printf "\\037HOME=%s\\n" "$HOME" >> "$LOG"\n' + body + "exit 0\n"
    )
    path.chmod(0o755)
    return path


def read_calls(directory: Path, name: str) -> list[list[str]]:
    log = directory / f"{name}.calls"
    if not log.exists():
        return []
    return [line.split("\x1f") for line in log.read_text().splitlines()]


CONFIG_ENV = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "GROK_HOME", "COPILOT_HOME", "CLINE_MCP_SETTINGS_PATH", "CLINE_DATA_DIR", "CLINE_DIR", "XDG_CONFIG_HOME")


class HermeticHostMixin(TempHomeMixin):
    """Host tests must never reach a real CLI, a real config directory or an environment override."""

    def setUp(self) -> None:
        super().setUp()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for var in CONFIG_ENV:
            os.environ.pop(var, None)
        which = mock.patch.object(connect.shutil, "which", return_value=None)  # no PATH lookups: only fake CLIs under the temp home
        which.start()
        self.addCleanup(which.stop)


@unittest.skipIf(sys.platform == "win32", "host helpers target macOS/Linux")
class ApplyPlanTests(HermeticHostMixin, unittest.TestCase):
    def test_edits_create_the_file_and_parents(self) -> None:
        home = self.make_home()
        plan = make_plan("cursor", HTTP, home=str(home))
        message = asyncio.run(apply_plan(plan, home=str(home)))
        path = home / ".cursor" / "mcp.json"
        self.assertEqual(json.loads(path.read_text()), {"mcpServers": {"parallels": render_entry("cursor", HTTP)}})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)  # it may hold a token
        self.assertIn(str(path), message)
        self.assertNotIn("tok-123", message)
        self.assertFalse((home / ".cursor" / "mcp.json.bak").exists())  # nothing to back up
        self.assertEqual([p.name for p in (home / ".cursor").iterdir()], ["mcp.json"])  # no temp files left behind

    def test_existing_file_is_backed_up_and_its_mode_kept(self) -> None:
        home = self.make_home()
        path = home / ".cursor" / "mcp.json"
        path.parent.mkdir()
        original = json_fixture("cursor")
        path.write_text(original)
        path.chmod(0o640)
        plan = make_plan("cursor", STDIO, existing=original, home=str(home))
        asyncio.run(apply_plan(plan, home=str(home)))
        self.assertEqual((home / ".cursor" / "mcp.json.bak").read_text(), original)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        data = json.loads(path.read_text())
        self.assertEqual(list(data["mcpServers"]), ["other", "remote", "parallels"])
        self.assertEqual(data["theme"], "dark")

    def test_a_stale_plan_does_not_clobber_newer_changes(self) -> None:
        home = self.make_home()
        path = home / ".cursor" / "mcp.json"
        path.parent.mkdir()
        original = json_fixture("cursor")
        path.write_text(original)
        plan = make_plan("cursor", STDIO, existing=original, home=str(home))
        # the editor rewrites its config between planning and applying
        changed = json.loads(original)
        changed["mcpServers"]["added-meanwhile"] = {"command": "new"}
        changed["theme"] = "light"
        path.write_text(json.dumps(changed, indent=2) + "\n")
        asyncio.run(apply_plan(plan, home=str(home)))
        data = json.loads(path.read_text())
        self.assertEqual(list(data["mcpServers"]), ["other", "remote", "added-meanwhile", "parallels"])
        self.assertEqual(data["theme"], "light")

    def test_disconnect_edits_apply_against_the_current_file(self) -> None:
        home = self.make_home()
        path = home / ".codex" / "config.toml"
        path.parent.mkdir()
        path.write_text(merge_config("codex", TOML_FIXTURE, "parallels", STDIO))
        plan = plan_disconnect("codex", "parallels", os_family="macos", home=str(home), existing_text=path.read_text(), prefer_cli=False, cli_available=False)
        path.write_text(path.read_text() + '\n[extra]\nx = 1\n')  # changed after planning
        asyncio.run(apply_plan(plan, home=str(home)))
        self.assertEqual(path.read_text(), TOML_FIXTURE + "\n[extra]\nx = 1\n")

    def test_unchanged_file_is_not_rewritten(self) -> None:
        home = self.make_home()
        path = home / ".cursor" / "mcp.json"
        path.parent.mkdir()
        content = merge_config("cursor", None, "parallels", STDIO)
        path.write_text(content)
        stale = ConnectPlan("cursor", "parallels", [], [FileEdit(str(path), content)], "x", "connect", STDIO)
        message = asyncio.run(apply_plan(stale, home=str(home)))
        self.assertIn("already up to date", message)
        self.assertFalse((path.parent / "mcp.json.bak").exists())

    def test_symlinked_config_is_updated_in_place(self) -> None:
        home = self.make_home()
        dotfiles = home / "dotfiles"
        dotfiles.mkdir()
        target = dotfiles / "mcp.json"
        target.write_text("{}\n")
        link = home / ".cursor" / "mcp.json"
        link.parent.mkdir()
        link.symlink_to(target)
        plan = make_plan("cursor", STDIO, existing="{}\n", home=str(home))
        asyncio.run(apply_plan(plan, home=str(home)))
        self.assertTrue(link.is_symlink())
        self.assertIn("parallels", target.read_text())
        self.assertTrue((dotfiles / "mcp.json.bak").exists())

    def test_hand_built_plans_write_their_content(self) -> None:
        home = self.make_home()
        path = home / "x" / "config.json"
        plan = ConnectPlan("cursor", "parallels", [], [FileEdit(str(path), '{"a": 1}\n')], "hand built")
        asyncio.run(apply_plan(plan, home=str(home)))
        self.assertEqual(path.read_text(), '{"a": 1}\n')

    def test_empty_plan_is_a_no_op(self) -> None:
        plan = make_plan("cursor", STDIO, existing=merge_config("cursor", None, "parallels", STDIO))
        self.assertEqual(asyncio.run(apply_plan(plan)), plan.summary)

    def test_unwritable_target_is_a_connect_error(self) -> None:
        home = self.make_home()
        blocker = home / ".cursor"
        blocker.write_text("i am a file, not a directory")
        with self.assertRaises(ConnectError):
            asyncio.run(apply_plan(make_plan("cursor", STDIO, home=str(home)), home=str(home)))

    def test_commands_run_in_order_with_the_given_home(self) -> None:
        home = self.make_home()
        bin_dir = home / ".local" / "bin"
        write_fake_cli(bin_dir, "claude")
        existing = json.dumps({"mcpServers": {"parallels": {"type": "stdio", "command": "old"}}})
        plan = make_plan("claude-code", HTTP, existing=existing, cli=True, home=str(home))
        message = asyncio.run(apply_plan(plan, home=str(home)))
        calls = read_calls(bin_dir, "claude")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][:5], ["mcp", "remove", "--scope", "user", "parallels"])
        self.assertEqual(calls[1][:8], ["mcp", "add", "--transport", "http", "--scope", "user", "parallels", HTTP.url])
        self.assertEqual(calls[1][8:10], ["--header", "Authorization: Bearer tok-123"])
        self.assertTrue(all(c[-1] == f"HOME={home}" for c in calls))
        self.assertNotIn("tok-123", message)
        self.assertIn("claude mcp add", message)
        self.assertFalse((home / ".claude.json").exists())  # the CLI did the work, no file fallback

    def test_failing_command_falls_back_to_the_file(self) -> None:
        home = self.make_home()
        bin_dir = home / ".local" / "bin"
        write_fake_cli(bin_dir, "claude", body='echo "denied for Bearer tok-123" >&2\nexit 7\n')
        plan = make_plan("claude-code", HTTP, cli=True, home=str(home))
        message = asyncio.run(apply_plan(plan, home=str(home)))
        self.assertIn("CLI failed", message)
        self.assertIn("exit 7", message)
        self.assertNotIn("tok-123", message)
        self.assertEqual(json.loads((home / ".claude.json").read_text())["mcpServers"]["parallels"], render_entry("claude-code", HTTP))

    def test_failing_command_without_a_fallback_raises(self) -> None:
        home = self.make_home()
        bin_dir = home / ".local" / "bin"
        write_fake_cli(bin_dir, "codex", body='echo "boom TOKEN-XYZ" >&2\nexit 2\n')
        plan = ConnectPlan("codex", "parallels", [Command(["codex", "mcp", "add", "--env", "T=TOKEN-XYZ", "parallels", "--", "x"])], [], "s")
        with self.assertRaises(ConnectError) as ctx:
            asyncio.run(apply_plan(plan, home=str(home)))
        self.assertIn("exit 2", str(ctx.exception))
        self.assertNotIn("TOKEN-XYZ", str(ctx.exception))
        self.assertIn("boom", str(ctx.exception))

    def test_a_missing_cli_is_a_connect_error(self) -> None:
        home = self.make_home()
        plan = ConnectPlan("x", "parallels", [Command(["definitely-not-installed-cli-xyz", "mcp", "add"])], [], "s")
        with self.assertRaises(ConnectError):
            asyncio.run(apply_plan(plan, home=str(home)))

    def test_timeout_kills_the_command(self) -> None:
        home = self.make_home()
        bin_dir = home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        script = bin_dir / "agy"
        script.write_text("#!/bin/sh\nexec sleep 30\n")
        script.chmod(0o755)
        plan = ConnectPlan("antigravity", "parallels", [Command(["agy", "mcp", "add", "parallels", "--", "x"])], [], "s")
        with self.assertRaises(ConnectError) as ctx:
            asyncio.run(apply_plan(plan, home=str(home), timeout=0.5))
        self.assertIn("timed out", str(ctx.exception))

    def test_commands_are_argv_not_shell(self) -> None:
        home = self.make_home()
        bin_dir = home / ".local" / "bin"
        write_fake_cli(bin_dir, "grok")
        sneaky = StdioServer("/opt/x; touch pwned", ["$(touch pwned)", "`id`", "a b", "--flag"])
        plan = make_plan("grok", sneaky, cli=True, home=str(home))
        asyncio.run(apply_plan(plan, home=str(home)))
        (call,) = read_calls(bin_dir, "grok")
        self.assertEqual(call[-5:-1], ["$(touch pwned)", "`id`", "a b", "--flag"])
        self.assertIn("/opt/x; touch pwned", call)
        self.assertFalse(Path("pwned").exists())
        self.assertFalse((home / "pwned").exists())


@unittest.skipIf(sys.platform == "win32", "host helpers target macOS/Linux")
class HostHelperTests(HermeticHostMixin, unittest.TestCase):
    def test_find_cli(self) -> None:
        home = self.make_home()
        bin_dir = home / "bin"
        write_fake_cli(bin_dir, "mytool")
        (bin_dir / "notexec").write_text("x")
        self.assertEqual(find_cli("mytool", str(home), search_dirs=[str(bin_dir)]), str(bin_dir / "mytool"))
        self.assertIsNone(find_cli("notexec", str(home), search_dirs=[str(bin_dir)]))
        self.assertIsNone(find_cli("mytool", str(home), search_dirs=[]))
        # default search order starts at ~/.local/bin, relative to the given home
        write_fake_cli(home / ".local" / "bin", "homebinned")
        self.assertEqual(find_cli("homebinned", str(home)), str(home / ".local" / "bin" / "homebinned"))
        write_fake_cli(home / ".grok" / "bin", "grok-like")
        self.assertIsNone(find_cli("grok-like", str(home), search_dirs=[str(home / ".local" / "bin")]))
        self.assertEqual(find_cli("grok-like", str(home), extra_dirs=[".grok/bin"]), str(home / ".grok" / "bin" / "grok-like"))

    def test_detect_agents_in_a_fake_home(self) -> None:
        home = self.make_home()
        apps = home / "Applications"
        (apps / "Claude.app").mkdir(parents=True)
        (home / ".cursor").mkdir()
        (home / ".codex").mkdir()
        (home / ".codex" / "config.toml").write_text(merge_config("codex", None, "parallels", STDIO))
        write_fake_cli(home / "bin", "claude")
        write_fake_cli(home / ".grok" / "bin", "grok")
        (home / ".gemini" / "config").mkdir(parents=True)  # Antigravity's config dir, which must not make Gemini look installed
        results = detect_agents(
            str(home), search_dirs=[str(home / "bin"), str(home / ".grok" / "bin")], applications_dirs=[str(apps), str(home / "nowhere")]
        )
        by_id = {r["id"]: r for r in results}
        self.assertEqual([r["id"] for r in results], list(AGENTS))
        for r in results:
            self.assertEqual(set(r) >= {"id", "name", "detected", "configured", "notes"}, True)
            self.assertIsInstance(r["detected"], bool)
            self.assertIsInstance(r["configured"], bool)
            self.assertEqual(r["name"], AGENTS[r["id"]].name)
        self.assertTrue(by_id["claude-code"]["detected"])
        self.assertEqual(by_id["claude-code"]["cli"], str(home / "bin" / "claude"))
        self.assertTrue(by_id["claude-desktop"]["detected"])  # app bundle
        self.assertTrue(by_id["cursor"]["detected"])  # config dir
        self.assertTrue(by_id["codex"]["detected"])
        self.assertTrue(by_id["codex"]["configured"])
        self.assertTrue(by_id["grok"]["detected"])
        self.assertTrue(by_id["antigravity"]["detected"])
        self.assertFalse(by_id["gemini"]["detected"])
        self.assertFalse(by_id["vscode"]["detected"])
        self.assertFalse(by_id["windsurf"]["detected"])
        self.assertFalse(any(r["configured"] for r in results if r["id"] != "codex"))
        self.assertEqual(by_id["codex"]["config_path"], str(home / ".codex" / "config.toml"))

    def test_detect_agents_hermetic_default(self) -> None:
        home = self.make_home()
        results = detect_agents(str(home), search_dirs=[], applications_dirs=[])
        self.assertFalse(any(r["detected"] or r["configured"] for r in results))

    def test_cline_detection_by_extension_glob(self) -> None:
        home = self.make_home()
        (home / ".vscode" / "extensions" / "saoudrizwan.claude-dev-4.1.9").mkdir(parents=True)
        by_id = {r["id"]: r for r in detect_agents(str(home), search_dirs=[], applications_dirs=[])}
        self.assertTrue(by_id["cline"]["detected"])

    def test_is_configured(self) -> None:
        home = self.make_home()
        self.assertFalse(is_configured("cursor", "parallels", str(home)))
        for agent in AGENTS:
            path = Path(resolve_config_path(agent, str(home)))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(merge_config(agent, None, "parallels", STDIO))
            with self.subTest(agent=agent):
                self.assertTrue(is_configured(agent, "parallels", str(home)))
                self.assertFalse(is_configured(agent, "other", str(home)))
                self.assertTrue(is_configured(agent, home=str(home)))  # default server name
        (home / ".cursor" / "mcp.json").write_text("{ broken")
        self.assertFalse(is_configured("cursor", "parallels", str(home)))  # never raises
        (home / ".codex" / "config.toml").write_text('[mcp_servers]\nparallels.command = "x"\n')
        self.assertTrue(is_configured("codex", "parallels", str(home)))  # a layout we will not edit is still "there"

    def test_environment_overrides_apply_to_the_real_home_only(self) -> None:
        home = self.make_home()
        decoy = home / "decoy"
        decoy.mkdir()
        (decoy / "config.toml").write_text(merge_config("codex", None, "parallels", STDIO))
        (decoy / ".claude.json").write_text(merge_config("claude-code", None, "parallels", STDIO))
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(decoy), "CLAUDE_CONFIG_DIR": str(decoy)}):
            fake = self.make_home()
            self.assertFalse(is_configured("codex", "parallels", str(fake)))  # explicit home: no environment lookups
            self.assertEqual(resolve_config_path("codex", str(fake)), str(fake / ".codex" / "config.toml"))
            self.assertTrue(is_configured("codex", "parallels"))  # real home: CODEX_HOME applies
            self.assertEqual(resolve_config_path("codex"), str(decoy / "config.toml"))
            self.assertEqual(resolve_config_path("claude-code"), str(decoy / ".claude.json"))
            self.assertTrue(is_configured("claude-code", "parallels"))
        with mock.patch.dict(os.environ, {"CLINE_MCP_SETTINGS_PATH": str(decoy / "c.json"), "XDG_CONFIG_HOME": str(decoy)}):
            self.assertEqual(resolve_config_path("cline"), str(decoy / "c.json"))
            self.assertEqual(resolve_config_path("devin"), str(decoy / "devin" / "mcp_config.json"))
            self.assertEqual(resolve_config_path("cline", str(home)), str(home / ".cline" / "data" / "settings" / "cline_mcp_settings.json"))

    def test_resolve_prefers_an_existing_candidate(self) -> None:
        home = self.make_home()
        self.assertEqual(resolve_config_path("opencode", str(home)), str(home / ".config" / "opencode" / "opencode.json"))
        jsonc = home / ".config" / "opencode" / "opencode.jsonc"
        jsonc.parent.mkdir(parents=True)
        jsonc.write_text('{\n  // mine\n  "mcp": {}\n}\n')
        self.assertEqual(resolve_config_path("opencode", str(home)), str(jsonc))
        plan = plan_connect_host("opencode", "parallels", STDIO, home=str(home))
        asyncio.run(apply_plan(plan, home=str(home)))
        text = jsonc.read_text()
        self.assertIn("// mine", text)
        self.assertEqual(json.loads(strip_jsonc(text))["mcp"]["parallels"], render_entry("opencode", STDIO))
        self.assertFalse((home / ".config" / "opencode" / "opencode.json").exists())
        legacy = home / "Library" / "Application Support" / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "settings"
        if sys.platform != "darwin":
            legacy = home / ".config" / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "settings"
        legacy.mkdir(parents=True)
        (legacy / "cline_mcp_settings.json").write_text('{"mcpServers": {}}')
        self.assertEqual(resolve_config_path("cline", str(home)), str(legacy / "cline_mcp_settings.json"))

    def test_host_round_trip_with_files(self) -> None:
        home = self.make_home()
        for agent in ("cursor", "codex", "zed", "vscode"):
            with self.subTest(agent=agent):
                plan = plan_connect_host(agent, "parallels", STDIO, home=str(home), search_dirs=[])
                self.assertEqual(plan.commands, [])
                asyncio.run(apply_plan(plan, home=str(home)))
                self.assertTrue(is_configured(agent, "parallels", str(home)))
                plan = plan_disconnect_host(agent, "parallels", home=str(home), search_dirs=[])
                asyncio.run(apply_plan(plan, home=str(home)))
                self.assertFalse(is_configured(agent, "parallels", str(home)))
                self.assertEqual(plan_disconnect_host(agent, "parallels", home=str(home), search_dirs=[]).edits, [])

    def test_host_plans_use_the_cli_when_it_exists(self) -> None:
        home = self.make_home()
        write_fake_cli(home / ".local" / "bin", "claude")
        plan = plan_connect_host("claude-code", "parallels", STDIO_BARE, home=str(home))
        self.assertEqual(plan.commands[0].argv[:3], ["claude", "mcp", "add"])
        self.assertEqual(plan.edits[0].path, str(home / ".claude.json"))
        self.assertEqual(plan_connect_host("claude-code", "parallels", STDIO_BARE, home=str(home), prefer_cli=False).commands, [])
        self.assertEqual(plan_connect_host("claude-code", "parallels", STDIO_BARE, home=str(home), search_dirs=[]).commands, [])
        # Antigravity's CLI is `agy`; it is found in ~/.local/bin too
        self.assertEqual(plan_connect_host("antigravity", "parallels", STDIO_BARE, home=str(home), search_dirs=[]).commands, [])


class FindingsFromTheCliTests(TempHomeMixin, unittest.TestCase):
    """Shapes captured from the real CLIs run in throwaway homes (see the comments in connect.py)."""

    def test_codex_cli_output_equals_our_stdio_block(self) -> None:
        # `codex mcp add p2 --env A=1 --env B=2 -- uv run --directory /repo parallels-pro-mcp` wrote exactly this
        cli_output = (
            '[mcp_servers.p2]\ncommand = "uv"\nargs = ["run", "--directory", "/repo", "parallels-pro-mcp"]\n\n[mcp_servers.p2.env]\nA = "1"\nB = "2"\n'
        )
        ours = merge_config("codex", None, "p2", StdioServer("uv", ["run", "--directory", "/repo", "parallels-pro-mcp"], {"A": "1", "B": "2"}))
        self.assertEqual(ours, cli_output)

    def test_claude_cli_output_equals_our_entries(self) -> None:
        self.assertEqual(
            render_entry("claude-code", StdioServer("uv", ["run", "--directory", "/repo", "parallels-pro-mcp"], {"A": "1", "B": "2"})),
            {"type": "stdio", "command": "uv", "args": ["run", "--directory", "/repo", "parallels-pro-mcp"], "env": {"A": "1", "B": "2"}},
        )
        self.assertEqual(
            render_entry("claude-code", HttpServer("http://10.211.55.2:7865/mcp", {"Authorization": "Bearer abc"})),
            {"type": "http", "url": "http://10.211.55.2:7865/mcp", "headers": {"Authorization": "Bearer abc"}},
        )

    def test_grok_cli_block_is_read_back(self) -> None:
        grok_text = (
            '[mcp_servers.p3]\nurl = "http://10.211.55.2:7865/mcp"\nenabled = true\n\n[mcp_servers.p3.headers]\nX-Two = "2"\nAuthorization = "Bearer abc"\n\n'
            '[mcp_servers.parallels]\ncommand = "/opt/x/changed"\nargs = []\nenabled = true\n'
        )
        self.assertTrue(connect._has_entry_toml(connect._IMPLS["grok"], grok_text, "p3"))
        out = merge_config("grok", grok_text, "p3", HTTP)
        self.assertTrue(out.startswith('[mcp_servers.p3]\nurl = "http://10.211.55.2:7865/mcp"\n\n[mcp_servers.p3.headers]\nAuthorization = "Bearer tok-123"\n\n[mcp_servers.parallels]'))
        self.assertEqual(merge_config("grok", grok_text, "p3", None), '[mcp_servers.parallels]\ncommand = "/opt/x/changed"\nargs = []\nenabled = true\n')

    def test_antigravity_cli_file_is_read_back(self) -> None:
        agy_text = '{\n  "mcpServers": {\n    "p3": {\n      "disabled": false,\n      "headers": {\n        "Authorization": "Bearer abc"\n      },\n      "serverUrl": "http://x/mcp"\n    }\n  }\n}'
        out = merge_config("antigravity", agy_text, "parallels", STDIO_BARE)
        self.assertEqual(list(json.loads(out)["mcpServers"]), ["p3", "parallels"])
        self.assertEqual(merge_config("antigravity", out, "parallels", None), agy_text)

    def test_copilot_cli_file_is_read_back(self) -> None:
        text = '{\n  "mcpServers": {\n    "p3": {\n      "tools": [\n        "*"\n      ],\n      "type": "http",\n      "url": "http://x/mcp"\n    }\n  }\n}'
        self.assertTrue(connect._has_entry_json(connect._IMPLS["copilot"], text, "p3"))
        self.assertEqual(merge_config("copilot", text, "p3", None), '{\n  "mcpServers": {}\n}')


if __name__ == "__main__":
    unittest.main()
