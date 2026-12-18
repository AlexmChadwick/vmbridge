"""One-click "connect an agent": inside a VM (connect_inside), on the Mac (connect_host) and as copy-paste snippets.

Everything the code can reach is faked.  The guest (its commands, its files, who is signed in), the VM list, the
policy and the Parallels network are scripted; the Mac's home is a temp directory; ``connect.find_cli`` and (where it
matters) ``connect.apply_plan`` are patched.  No agent CLI, no prlctl/prlsrvctl and no real agent config
(~/.claude.json, ~/.codex, ~/.gemini, ~/.cursor, ...) is ever started or touched.
"""

import atexit
import base64
import dataclasses
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

try:  # stdlib on 3.11+; without it the TOML checks fall back to substring checks
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None

_HOME = tempfile.mkdtemp(prefix="pmcp-test-agents-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
# Safety net: if anything here ever ran `security` by accident it would hit this missing file, not the login keychain.
os.environ.setdefault("PARALLELS_MCP_KEYCHAIN", os.path.join(_HOME, "never-created.keychain-db"))
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import agents, connect  # noqa: E402
from parallels_mcp.connect import DEFAULT_SERVER_NAME, AgentSpec, ConfigError, ConnectError, HttpServer, StdioServer  # noqa: E402
from parallels_mcp.files import DEFAULT_READ_BYTES, FileReadResult, FileWriteResult, GuestFileError, GuestFileService  # noqa: E402
from parallels_mcp.guest import GuestExecResult, GuestService, GuestSession, GuestSessionError  # noqa: E402
from parallels_mcp.policy import Policy, PolicyStore, VmPolicy  # noqa: E402
from parallels_mcp.vm import VmNotFoundError, VmService  # noqa: E402

UBUNTU = "11111111-1111-1111-1111-111111111111"
WINDOWS = "22222222-2222-2222-2222-222222222222"
MACOS = "33333333-3333-3333-3333-333333333333"
ODD = "44444444-4444-4444-4444-444444444444"  # a guest whose OS Parallels cannot classify
HOMES = {"linux": "/home/dev", "macos": "/Users/dev", "windows": "C:\\Users\\dev"}
TOKEN = "pmcp_SECRET-token_0123456789"
OLD_TOKEN = "pmcp_OLD-token_9876543210"
INSIDE_URL = "http://10.211.55.2:7865/mcp"

CLAUDE = "/home/dev/.claude.json"  # Claude Code's config in the Linux guest
CLAUDE_NOTE = connect.AGENTS["claude-code"].notes
CLAUDE_ADD = f"claude mcp add --transport http --scope user parallels {INSIDE_URL} --header 'Authorization: Bearer {TOKEN}'"
CLAUDE_ADD_LOGGED = f"$ claude mcp add --transport http --scope user parallels {INSIDE_URL} --header 'Authorization: ***'"
CLAUDE_REMOVE = "claude mcp remove --scope user parallels"
CLAUDE_REMOVE_LOGGED = "$ claude mcp remove --scope user parallels"


def claude_entry(token: str = TOKEN) -> dict[str, Any]:
    """The entry Claude Code keeps for this server (what `claude mcp add` writes)."""

    return {"type": "http", "url": INSIDE_URL, "headers": {"Authorization": f"Bearer {token}"}}


def claude_config(*, servers: dict[str, Any] | None = None, **settings: Any) -> str:
    """A ~/.claude.json with some unrelated settings and the given MCP servers."""

    return json.dumps({"theme": "dark", "numStartups": 12, **settings, "mcpServers": servers or {}}, indent=2) + "\n"


OTHER_SERVER = {"type": "stdio", "command": "uvx", "args": ["kagi-mcp"], "env": {}}

# These relocate an agent's config away from $HOME.  Ubuntu GitHub runners set
# XDG_CONFIG_HOME=/home/runner/.config; leaving it in place makes Devin, OpenCode and Zed
# resolve outside the temp home that these tests stand in for the real one.
CONFIG_ENV = (
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "GROK_HOME",
    "COPILOT_HOME",
    "CLINE_MCP_SETTINGS_PATH",
    "CLINE_DATA_DIR",
    "CLINE_DIR",
    "XDG_CONFIG_HOME",
)


def forbid_real_processes(testcase: unittest.TestCase) -> None:
    """Safety net: starting any real process (prlctl, prlsrvctl, osascript, security, an agent CLI, ...) fails the test loudly."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"a test started a real process: {args[:1]!r}")

    for target in ("subprocess.run", "subprocess.Popen", "asyncio.create_subprocess_exec", "asyncio.create_subprocess_shell", "os.system"):
        patcher = mock.patch(target, side_effect=refuse)
        patcher.start()
        testcase.addCleanup(patcher.stop)


# ------------------------------------------------------------------------------------------------ the guest


class Guest:
    """One guest OS as ``connect_inside`` sees it, behind services-shaped mocks (see ``services``).

    The mocks are specced on the real service classes, so a call the real service would refuse (a wrong keyword, a
    missing argument) fails the test; what the calls *do* is scripted here.  ``events`` is the ordered record of
    everything that touched the guest: ``("session",)``, ``("windows-home", script)``, ``("read", path)``,
    ``("probe", script)``, ``("cli", script)``, ``("write", path)`` and ``("exec", argv)``.
    """

    UUIDS = {"linux": UBUNTU, "macos": MACOS, "windows": WINDOWS, "other": ODD}
    NAMES = {"linux": "Ubuntu Dev", "macos": "macOS Sonoma", "windows": "Windows 11", "other": "Mystery"}

    def __init__(self, family: str = "linux", *, token: str | None = TOKEN, inside_agent: bool = True) -> None:
        self.reset(family, token=token, inside_agent=inside_agent)
        self.mocks = self._build_mocks()

    def reset(self, family: str = "linux", *, token: str | None = TOKEN, inside_agent: bool = True) -> None:
        """Back to a fresh guest of that OS family (the mocks stay wired to this object)."""

        self.family = family
        self.uuid = self.UUIDS[family]
        self.name = self.NAMES[family]
        self.home = HOMES.get(family, "/home/dev")
        self.token = token
        self.policy = Policy(vms={self.uuid: VmPolicy(inside_agent=inside_agent, token=token)})
        self.files: dict[str, bytes] = {}  # path -> bytes
        self.read_errors: dict[str, Exception] = {}  # path -> what reading it raises (the file may exist)
        self.write_error: Exception | None = None
        self.cli_installed = False  # does `command -v <agent cli>` find it?
        self.cli_runs: list[Any] = []  # what each agent CLI run returns, in order (default: success); a callable may edit files
        self.signed_in = True  # linux/macos: is there a user account?
        self.windows_home: GuestExecResult | None = None  # the "who is signed in" lookup on Windows (default: C:\Users\dev)
        self.events: list[tuple] = []
        self.vm_args: list[str] = []  # the `vm` argument of every guest/files call
        self.shell_calls: list[tuple[str, dict[str, Any]]] = []
        self.exec_calls: list[tuple[list[str], dict[str, Any]]] = []
        self.writes: list[tuple[str, str]] = []

    # -- what the tests read back ---------------------------------------------------------------

    def put(self, path: str, content: str | bytes) -> None:
        self.files[path] = content.encode("utf-8") if isinstance(content, str) else content

    def text(self, path: str) -> str:
        return self.files[path].decode("utf-8")

    def json(self, path: str) -> Any:
        return json.loads(self.text(path))

    def kinds(self) -> list[str]:
        return [event[0] for event in self.events]

    def cli_scripts(self) -> list[str]:
        return [event[1] for event in self.events if event[0] == "cli"]

    def result(self, stdout: str = "", stderr: str = "", returncode: int = 0) -> GuestExecResult:
        return GuestExecResult(
            vm=self.name, uuid=self.uuid, command=["x"], returncode=returncode, ok=returncode == 0, stdout=stdout, stderr=stderr
        )

    # -- the services connect_inside talks to -----------------------------------------------------

    def services(self) -> SimpleNamespace:
        return self.mocks

    def _build_mocks(self) -> SimpleNamespace:
        vms = mock.create_autospec(VmService, instance=True)
        vms.resolve.side_effect = self.resolve
        vms.os_family.side_effect = self.os_family
        policy = mock.create_autospec(PolicyStore, instance=True)
        policy.load.side_effect = lambda: self.policy
        guest = mock.create_autospec(GuestService, instance=True)
        guest.session.side_effect = self.session
        guest.run_shell.side_effect = self.run_shell
        guest.execute.side_effect = self.execute
        files = mock.create_autospec(GuestFileService, instance=True)
        files.read.side_effect = self.read
        files.write.side_effect = self.write
        return SimpleNamespace(vms=vms, policy=policy, guest=guest, files=files)

    async def resolve(self, name_or_uuid: str) -> str:
        if name_or_uuid.strip().strip("{}").lower() in {self.uuid, self.name.lower()}:
            return self.uuid
        raise VmNotFoundError(f"No VM named or identified by {name_or_uuid!r}. Registered VMs: {self.name}")

    async def os_family(self, name_or_uuid: str) -> str:
        await self.resolve(name_or_uuid)
        return self.family

    async def session(self, vm: str, **kwargs: Any) -> GuestSession | None:
        self.vm_args.append(vm)
        self.events.append(("session",))
        if not self.signed_in:
            return None
        return GuestSession(user="dev", uid=1000, home=self.home, signed_in=True)

    async def run_shell(self, vm: str, script: str, **kwargs: Any) -> GuestExecResult:
        self.vm_args.append(vm)
        self.shell_calls.append((script, kwargs))
        if script.startswith("$u = "):  # agents._guest_home on Windows
            self.events.append(("windows-home", script))
            return self.windows_home or self.result(stdout=self.home + "\r\n")
        if script.startswith(("command -v ", "Get-Command ")):  # "is the agent's CLI installed?"
            self.events.append(("probe", script))
            return self.result(stdout="yes\n") if self.cli_installed else self.result(returncode=1)
        self.events.append(("cli", script))  # anything else is the agent's own CLI
        outcome = self.cli_runs.pop(0) if self.cli_runs else None
        if callable(outcome):
            outcome = outcome(self)
        return outcome or self.result(stdout="Added.\n")

    async def execute(self, vm: str, command: list[str], **kwargs: Any) -> GuestExecResult:
        self.vm_args.append(vm)
        self.events.append(("exec", list(command)))
        self.exec_calls.append((list(command), kwargs))
        return self.result()

    async def read(
        self, vm: str, path: str, *, offset: int = 0, max_bytes: int = DEFAULT_READ_BYTES, admin: bool = False
    ) -> FileReadResult:
        """Like GuestFileService.read: one window of the file, as text when it is UTF-8 and base64 otherwise."""

        self.vm_args.append(vm)
        self.events.append(("read", path))
        if path in self.read_errors:
            raise self.read_errors[path]
        if path not in self.files:
            raise GuestFileError(f"No such file: {path}")
        data = self.files[path]
        chunk = data[offset : offset + max_bytes]
        try:
            content, encoding = chunk.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            content, encoding = base64.b64encode(chunk).decode("ascii"), "base64"
        return FileReadResult(
            vm=vm, path=path, size=len(data), offset=offset, bytes_read=len(chunk), encoding=encoding, content=content,
            eof=offset + len(chunk) >= len(data),
        )

    async def write(
        self, vm: str, path: str, content: str | bytes, *, append: bool = False, make_dirs: bool = True, admin: bool = False
    ) -> FileWriteResult:
        self.vm_args.append(vm)
        self.events.append(("write", path))
        if self.write_error:
            raise self.write_error
        text = content if isinstance(content, str) else content.decode("utf-8")
        self.writes.append((path, text))
        self.put(path, text)
        return FileWriteResult(vm=vm, path=path, bytes_written=len(text.encode("utf-8")), appended=append)


# ------------------------------------------------------------------------------------------------ test cases


class InsideTestCase(unittest.IsolatedAsyncioTestCase):
    """``agents.connect_inside`` against a scripted guest."""

    family = "linux"

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="pmcp-test-agents-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = mock.patch.dict(
            os.environ,
            {"PARALLELS_MCP_HOME": str(self.tmp / "state"), "PARALLELS_MCP_NO_ELICIT": "1",
             "PARALLELS_MCP_KEYCHAIN": str(self.tmp / "never-created.keychain-db")},
        )
        env.start()
        self.addCleanup(env.stop)
        for var in CONFIG_ENV:
            os.environ.pop(var, None)
        forbid_real_processes(self)
        self.use(self.family)
        # The real inside_urls runs `prlsrvctl`; connect_inside imports both of these inside the function.
        self.inside_urls = self.start(mock.patch("parallels_mcp.daemon.inside_urls", autospec=True, return_value=[INSIDE_URL]))
        self.start(mock.patch("parallels_mcp.services.get_services", autospec=True, side_effect=lambda: self.services))

    def start(self, patcher: Any) -> Any:
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def use(self, family: str, **kwargs: Any) -> Guest:
        """Switch to a fresh guest of that OS family (building the spec'd mocks once per test keeps the matrix tests quick)."""

        if hasattr(self, "guest"):
            self.guest.reset(family, **kwargs)
        else:
            self.guest = Guest(family, **kwargs)
            self.services = self.guest.services()
        return self.guest

    async def connect(self, agent: str = "claude-code", *, remove: bool = False, vm: str | None = None) -> dict[str, Any]:
        result = await agents.connect_inside(agent, vm or self.guest.name, remove=remove)
        if self.guest.token:
            self.assertNotIn(self.guest.token, json.dumps(result), "the VM's bearer token leaked into the result")
        return result

    def assertNothingRan(self) -> None:
        self.assertEqual(self.guest.events, [], "nothing may touch the guest")

    def assertNoChangeMade(self) -> None:
        self.assertEqual(self.guest.cli_scripts(), [])
        self.assertEqual(self.guest.writes, [])
        self.assertEqual(self.guest.exec_calls, [])


# ================================================================================================
# inside_snippets
# ================================================================================================


class InsideSnippetsTests(unittest.TestCase):
    def test_nothing_is_offered_without_a_url_or_a_token(self) -> None:
        for url, token in ((None, TOKEN), ("", TOKEN), (INSIDE_URL, None), (INSIDE_URL, ""), (None, None), ("", "")):
            with self.subTest(url=url, token=token):
                self.assertEqual(agents.inside_snippets(url, token), {})

    def test_a_snippet_is_offered_for_each_agent_that_can_run_inside_a_vm(self) -> None:
        snippets = agents.inside_snippets(INSIDE_URL, TOKEN)
        self.assertEqual(set(snippets), {"claude-code", "json", "codex", "gemini", "cursor", "vscode"})
        for name, text in snippets.items():
            with self.subTest(snippet=name):
                self.assertIsInstance(text, str)
                self.assertIn(INSIDE_URL, text)
                self.assertIn(TOKEN, text)

    def test_the_claude_code_snippet_is_the_command_connect_runs_inside_the_vm(self) -> None:
        snippet = agents.inside_snippets(INSIDE_URL, TOKEN)["claude-code"]
        self.assertEqual(snippet, CLAUDE_ADD)
        plan = connect.plan_connect(
            "claude-code", DEFAULT_SERVER_NAME, HttpServer(INSIDE_URL, {"Authorization": f"Bearer {TOKEN}"}),
            os_family="linux", home="/home/dev", existing_text=None, prefer_cli=True, cli_available=True,
        )
        self.assertEqual(shlex.split(snippet), plan.commands[0].argv, "pasting the snippet in a shell runs the same argv")

    def test_the_json_snippet_parses_and_carries_the_bearer_header(self) -> None:
        data = json.loads(agents.inside_snippets(INSIDE_URL, TOKEN)["json"])
        self.assertEqual(data, {"mcpServers": {"parallels": claude_entry()}})
        self.assertEqual(data["mcpServers"][DEFAULT_SERVER_NAME]["headers"]["Authorization"], f"Bearer {TOKEN}")

    def test_the_file_snippets_are_what_connect_would_write_into_a_new_file(self) -> None:
        server = HttpServer(INSIDE_URL, {"Authorization": f"Bearer {TOKEN}"})
        snippets = agents.inside_snippets(INSIDE_URL, TOKEN)
        for agent in ("codex", "gemini", "cursor", "vscode"):
            with self.subTest(agent=agent):
                self.assertEqual(snippets[agent], connect.merge_config(agent, None, DEFAULT_SERVER_NAME, server))

    def test_the_json_file_snippets_are_valid_json_with_the_header(self) -> None:
        snippets = agents.inside_snippets(INSIDE_URL, TOKEN)
        gemini = json.loads(snippets["gemini"])["mcpServers"][DEFAULT_SERVER_NAME]
        self.assertEqual(gemini, {"httpUrl": INSIDE_URL, "headers": {"Authorization": f"Bearer {TOKEN}"}})
        cursor = json.loads(snippets["cursor"])["mcpServers"][DEFAULT_SERVER_NAME]
        self.assertEqual(cursor, {"url": INSIDE_URL, "headers": {"Authorization": f"Bearer {TOKEN}"}})
        vscode = json.loads(snippets["vscode"])["servers"][DEFAULT_SERVER_NAME]
        self.assertEqual(vscode, {"type": "http", "url": INSIDE_URL, "headers": {"Authorization": f"Bearer {TOKEN}"}})

    @unittest.skipIf(tomllib is None, "tomllib needs Python 3.11+")
    def test_the_codex_snippet_is_toml_with_the_header(self) -> None:
        data = tomllib.loads(agents.inside_snippets(INSIDE_URL, TOKEN)["codex"])
        self.assertEqual(data, {"mcp_servers": {"parallels": {"url": INSIDE_URL, "http_headers": {"Authorization": f"Bearer {TOKEN}"}}}})

    def test_a_url_the_file_formats_refuse_still_gives_the_two_generic_snippets(self) -> None:
        snippets = agents.inside_snippets("ftp://10.211.55.2/mcp", TOKEN)
        self.assertEqual(set(snippets), {"claude-code", "json"}, "merge_config rejects a non-http(s) URL, so those agents are skipped")


# ================================================================================================
# _guest_home
# ================================================================================================


class GuestHomeTests(InsideTestCase):
    async def test_linux_and_macos_use_the_signed_in_users_home(self) -> None:
        for family in ("linux", "macos"):
            with self.subTest(family=family):
                guest = self.use(family)
                self.assertEqual(await agents._guest_home(guest.uuid, family), HOMES[family])
                self.assertEqual(guest.shell_calls, [], "no shell is needed: the session lookup knows the home")

    async def test_a_guest_without_a_user_account_is_an_error(self) -> None:
        self.guest.signed_in = False
        with self.assertRaisesRegex(RuntimeError, "No user account found in the guest"):
            await agents._guest_home(self.guest.uuid, "linux")

    async def test_windows_asks_the_registry_as_admin_and_takes_the_last_line(self) -> None:
        guest = self.use("windows")
        guest.windows_home = guest.result(stdout="WARNING: something noisy\r\nC:\\Users\\dev\r\n")
        self.assertEqual(await agents._guest_home(guest.uuid, "windows"), "C:\\Users\\dev")
        [(script, kwargs)] = guest.shell_calls
        self.assertEqual(kwargs, {"admin": True})
        self.assertIn("Win32_ComputerSystem", script)
        self.assertIn("ProfileImagePath", script)
        self.assertEqual(guest.kinds(), ["windows-home"], "Windows guests have no session lookup")

    async def test_windows_with_nobody_signed_in_is_an_error(self) -> None:
        guest = self.use("windows")
        for outcome in (guest.result(returncode=3), guest.result(stdout=""), guest.result(stdout=" \r\n ")):
            with self.subTest(ok=outcome.ok, stdout=outcome.stdout):
                guest.windows_home = outcome
                with self.assertRaisesRegex(RuntimeError, "Nobody is signed in to the Windows guest"):
                    await agents._guest_home(guest.uuid, "windows")


# ================================================================================================
# connect_inside: refusals (nothing may run)
# ================================================================================================


class ConnectInsideRefusalTests(InsideTestCase):
    async def test_an_unknown_agent_is_refused_before_the_vm_is_even_looked_up(self) -> None:
        result = await self.connect("emacs")
        self.assertEqual(result, {"ok": False, "message": "Unknown agent 'emacs'"})
        self.services.vms.resolve.assert_not_awaited()
        self.inside_urls.assert_not_called()
        self.assertNothingRan()

    async def test_an_agent_that_cannot_use_a_remote_server_is_refused(self) -> None:
        stdio_only = AgentSpec("stdio-only", "Stdio Only", True, False, "https://example.com", "n/a", cli=None)
        with mock.patch.dict(connect.AGENTS, {"stdio-only": stdio_only}):
            result = await self.connect("stdio-only")
        self.assertEqual(
            result, {"ok": False, "message": "Stdio Only cannot use a remote (HTTP) MCP server, so it cannot be set up inside a VM."}
        )
        self.services.vms.resolve.assert_not_awaited()
        self.assertNothingRan()

    async def test_the_agent_inside_the_vm_switch_must_be_on(self) -> None:
        self.guest.policy.vms[UBUNTU].inside_agent = False
        result = await self.connect()
        self.assertEqual(result, {"ok": False, "message": "Turn on 'Agent inside the VM' for this VM first."})
        self.inside_urls.assert_not_called()
        self.assertNothingRan()

    async def test_a_vm_without_a_token_is_refused_even_with_the_switch_on(self) -> None:
        self.guest.policy.vms[UBUNTU].token = None
        result = await self.connect()
        self.assertEqual(result, {"ok": False, "message": "Turn on 'Agent inside the VM' for this VM first."})
        self.assertNothingRan()

    async def test_a_vm_the_policy_has_never_heard_of_is_refused(self) -> None:
        self.guest.policy = Policy()
        result = await self.connect()
        self.assertEqual(result, {"ok": False, "message": "Turn on 'Agent inside the VM' for this VM first."})
        self.assertNothingRan()

    async def test_the_policy_is_looked_up_by_the_resolved_uuid_not_the_name(self) -> None:
        self.guest.policy = Policy(vms={"Ubuntu Dev": VmPolicy(inside_agent=True, token=TOKEN)})
        result = await self.connect()
        self.assertFalse(result["ok"])
        self.assertNothingRan()

    async def test_no_shared_network_address_means_the_vm_cannot_reach_the_daemon(self) -> None:
        self.inside_urls.return_value = []
        result = await self.connect()
        self.assertEqual(
            result, {"ok": False, "message": "The Mac has no Parallels Shared network address, so a VM cannot reach the daemon."}
        )
        self.services.vms.os_family.assert_not_awaited()
        self.assertNothingRan()

    async def test_a_guest_os_that_is_not_linux_macos_or_windows_is_refused(self) -> None:
        guest = self.use("other")
        result = await self.connect()
        self.assertEqual(result, {"ok": False, "message": "Unsupported guest OS family 'other'"})
        self.assertEqual(guest.events, [])

    async def test_an_unknown_vm_raises_the_lookup_error(self) -> None:
        with self.assertRaises(VmNotFoundError):
            await self.connect(vm="No Such VM")
        self.assertNothingRan()

    async def test_the_vm_can_be_named_by_uuid_or_by_name(self) -> None:
        for vm in (UBUNTU, "{" + UBUNTU + "}", "Ubuntu Dev"):
            with self.subTest(vm=vm):
                self.guest.files.clear()
                self.assertTrue((await self.connect(vm=vm))["ok"])

    async def test_a_linux_guest_with_nobody_signed_in_raises_and_writes_nothing(self) -> None:
        self.guest.signed_in = False
        with self.assertRaisesRegex(RuntimeError, "No user account found in the guest"):
            await self.connect()
        self.assertEqual(self.guest.writes, [])
        self.assertEqual(self.guest.exec_calls, [])

    async def test_a_failed_who_is_signed_in_lookup_is_raised_not_guessed(self) -> None:
        self.services.guest.session.side_effect = GuestSessionError("Could not find out who is signed in to the guest: boom")
        with self.assertRaisesRegex(GuestSessionError, "boom"):
            await self.connect()
        self.assertEqual(self.guest.writes, [])
        self.assertEqual(self.guest.exec_calls, [])

    async def test_a_windows_guest_with_nobody_signed_in_raises_and_writes_nothing(self) -> None:
        guest = self.use("windows")
        guest.windows_home = guest.result(returncode=3)
        with self.assertRaisesRegex(RuntimeError, "Nobody is signed in to the Windows guest"):
            await self.connect()
        self.assertEqual(guest.writes, [])
        self.assertEqual(guest.kinds(), ["windows-home"])


# ================================================================================================
# connect_inside: the agent's own CLI does the work
# ================================================================================================


class ConnectInsideViaCliTests(InsideTestCase):
    async def test_the_cli_runs_with_the_real_token_and_no_file_is_touched(self) -> None:
        self.guest.cli_installed = True
        result = await self.connect()
        self.assertEqual(
            result,
            {
                "ok": True,
                "message": "Add MCP server 'parallels' to Claude Code with `claude mcp add` (user scope) inside the VM. " + CLAUDE_NOTE,
                "log": CLAUDE_ADD_LOGGED + " -> exit 0",
            },
        )
        self.assertEqual(self.guest.cli_scripts(), [CLAUDE_ADD], "the guest needs the real token to register the server")
        self.assertEqual(self.guest.writes, [], "the agent's own CLI did it; the file edit is only the fallback")
        self.assertEqual(self.guest.exec_calls, [(["chmod", "600", CLAUDE], {})], "the file the CLI wrote is locked down")

    async def test_the_order_is_session_read_probe_then_the_cli(self) -> None:
        self.guest.cli_installed = True
        await self.connect()
        self.assertEqual(self.guest.kinds(), ["session", "read", "probe", "cli", "exec"])
        self.assertEqual(self.guest.events[1], ("read", CLAUDE))

    async def test_the_probe_is_a_plain_command_v_and_the_cli_gets_a_two_minute_timeout(self) -> None:
        self.guest.cli_installed = True
        await self.connect()
        probe, cli = self.guest.shell_calls
        self.assertEqual(probe, ("command -v claude >/dev/null 2>&1 && echo yes", {}))
        self.assertEqual(cli, (CLAUDE_ADD, {"timeout": 120}))

    async def test_a_cli_that_is_not_installed_is_not_run(self) -> None:
        self.guest.cli_installed = False
        result = await self.connect()
        self.assertTrue(result["ok"])
        self.assertEqual(self.guest.cli_scripts(), [])
        self.assertEqual(self.guest.kinds().count("probe"), 1)

    async def test_the_probe_must_print_yes(self) -> None:
        async def odd_probe(vm: str, script: str, **kwargs: Any) -> GuestExecResult:
            if script.startswith("command -v"):
                return self.guest.result(stdout="/usr/bin/claude\n")  # exit 0 but not the word `yes`
            return self.guest.result()

        self.services.guest.run_shell.side_effect = odd_probe
        result = await self.connect()
        self.assertTrue(result["ok"])
        self.assertEqual([path for path, _ in self.guest.writes], [CLAUDE], "an unconfirmed CLI is treated as missing")

    async def test_an_agent_without_a_cli_is_never_probed(self) -> None:
        result = await self.connect("cursor")
        self.assertTrue(result["ok"])
        self.assertEqual(self.guest.shell_calls, [])

    async def test_an_existing_entry_is_removed_first_because_claude_refuses_duplicates(self) -> None:
        self.guest.cli_installed = True
        self.guest.put(CLAUDE, claude_config(servers={"parallels": claude_entry(OLD_TOKEN), "other": OTHER_SERVER}))
        result = await self.connect()
        self.assertEqual(self.guest.cli_scripts(), [CLAUDE_REMOVE, CLAUDE_ADD])
        self.assertEqual(result["log"], f"{CLAUDE_REMOVE_LOGGED} -> exit 0\n{CLAUDE_ADD_LOGGED} -> exit 0")
        self.assertEqual(self.guest.writes, [])
        self.assertNotIn(OLD_TOKEN, json.dumps(result))

    async def test_an_entry_that_is_already_exactly_right_is_left_alone(self) -> None:
        self.guest.cli_installed = True
        self.guest.put(CLAUDE, claude_config(servers={"parallels": claude_entry(), "other": OTHER_SERVER}))
        before = self.guest.files[CLAUDE]
        result = await self.connect()
        self.assertEqual(
            result,
            {"ok": True, "message": "Claude Code already has MCP server 'parallels' configured; nothing to change inside the VM. " + CLAUDE_NOTE, "log": ""},
        )
        self.assertEqual(self.guest.cli_scripts(), [], "nothing to run even though the CLI is installed")
        self.assertEqual(self.guest.writes, [])
        self.assertEqual(self.guest.exec_calls, [])
        self.assertEqual(self.guest.files[CLAUDE], before)

    async def test_gemini_replaces_in_place_so_no_remove_comes_first(self) -> None:
        self.guest.cli_installed = True
        path = "/home/dev/.gemini/settings.json"
        self.guest.put(path, json.dumps({"mcpServers": {"parallels": {"httpUrl": "http://old/mcp"}}}, indent=2) + "\n")
        result = await self.connect("gemini")
        self.assertEqual(
            self.guest.cli_scripts(),
            [f"gemini mcp add --scope user --transport http -H 'Authorization: Bearer {TOKEN}' parallels {INSIDE_URL}"],
        )
        self.assertEqual(result["log"], f"$ gemini mcp add --scope user --transport http -H 'Authorization: ***' parallels {INSIDE_URL} -> exit 0")
        self.assertEqual(self.guest.writes, [])

    async def test_codex_cannot_set_headers_so_even_an_installed_cli_is_not_used(self) -> None:
        self.guest.cli_installed = True
        result = await self.connect("codex")
        self.assertTrue(result["ok"])
        self.assertIn("probe", self.guest.kinds(), "the CLI is looked for ...")
        self.assertEqual(self.guest.cli_scripts(), [], "... but `codex mcp add` has no flag for a bearer header")
        self.assertEqual([path for path, _ in self.guest.writes], ["/home/dev/.codex/config.toml"])
        self.assertEqual(self.guest.exec_calls, [(["chmod", "600", "/home/dev/.codex/config.toml"], {})])

    async def test_the_config_a_cli_wrote_is_locked_down_like_one_we_wrote(self) -> None:
        self.guest.cli_installed = True
        path = "/home/dev/.gemini/settings.json"
        await self.connect("gemini")
        self.assertEqual(len(self.guest.cli_scripts()), 1, "the CLI route ran")
        self.assertTrue(
            any(argv[:2] == ["chmod", "600"] and argv[-1] == path for argv, _ in self.guest.exec_calls),
            f"nothing locked {path} down: {self.guest.exec_calls}",
        )

    async def test_macos_guests_run_the_same_commands_against_their_own_home(self) -> None:
        guest = self.use("macos")
        guest.cli_installed = True
        guest.put("/Users/dev/.claude.json", claude_config(servers={"parallels": claude_entry(OLD_TOKEN)}))
        result = await self.connect()
        self.assertTrue(result["ok"])
        self.assertEqual(guest.cli_scripts(), [CLAUDE_REMOVE, CLAUDE_ADD])
        self.assertEqual(guest.events[1], ("read", "/Users/dev/.claude.json"))
        self.assertEqual(guest.writes, [])


# ================================================================================================
# connect_inside: the CLI fails, the file is the fallback
# ================================================================================================


class ConnectInsideCliFallbackTests(InsideTestCase):
    def failing_cli(self, stderr: str = "error: something went wrong") -> GuestExecResult:
        return self.guest.result(stderr=stderr, returncode=1)

    async def test_a_failing_cli_falls_back_to_the_file_which_is_then_locked_down(self) -> None:
        self.guest.cli_installed = True
        self.guest.cli_runs = [self.failing_cli()]
        result = await self.connect()
        self.assertEqual(
            result,
            {
                "ok": True,
                "message": f"Add MCP server 'parallels' to Claude Code by updating {CLAUDE} inside the VM. " + CLAUDE_NOTE,
                "log": f"{CLAUDE_ADD_LOGGED} -> exit 1\nfalling back to editing {CLAUDE}\nwrote {CLAUDE}",
            },
        )
        self.assertEqual(self.guest.json(CLAUDE), {"mcpServers": {"parallels": claude_entry()}})
        self.assertEqual(self.guest.exec_calls, [(["chmod", "600", CLAUDE], {})])

    async def test_the_file_is_read_again_after_the_cli_failed_and_locked_after_it_was_written(self) -> None:
        self.guest.cli_installed = True
        self.guest.cli_runs = [self.failing_cli()]
        await self.connect()
        self.assertEqual(self.guest.kinds(), ["session", "read", "probe", "cli", "read", "write", "exec"])

    async def test_the_fallback_merges_against_what_the_cli_left_behind_not_the_stale_copy(self) -> None:
        self.guest.cli_installed = True
        self.guest.put(CLAUDE, claude_config())

        def half_done(guest: Guest) -> GuestExecResult:  # the CLI added another server, then died
            guest.put(CLAUDE, claude_config(servers={"other": OTHER_SERVER}, lastSeen="today"))
            return self.failing_cli()

        self.guest.cli_runs = [half_done]
        await self.connect()
        written = self.guest.json(CLAUDE)
        self.assertEqual(written["mcpServers"], {"other": OTHER_SERVER, "parallels": claude_entry()})
        self.assertEqual(written["lastSeen"], "today", "what the CLI changed survives")
        self.assertEqual(written["theme"], "dark")

    async def test_a_cli_that_failed_after_writing_the_right_entry_needs_no_edit(self) -> None:
        self.guest.cli_installed = True

        def wrote_it_then_died(guest: Guest) -> GuestExecResult:
            guest.put(CLAUDE, claude_config(servers={"parallels": claude_entry()}))
            return self.failing_cli()

        self.guest.cli_runs = [wrote_it_then_died]
        result = await self.connect()
        self.assertTrue(result["ok"])
        self.assertTrue(result["message"].startswith("Claude Code already has MCP server 'parallels' configured; nothing to change inside the VM."))
        self.assertEqual(result["log"], f"{CLAUDE_ADD_LOGGED} -> exit 1\nfalling back to editing {CLAUDE}")
        self.assertEqual(self.guest.writes, [])
        self.assertEqual(self.guest.exec_calls, [])

    async def test_the_sequence_stops_at_the_first_failing_command(self) -> None:
        self.guest.cli_installed = True
        self.guest.put(CLAUDE, claude_config(servers={"parallels": claude_entry(OLD_TOKEN), "other": OTHER_SERVER}))
        self.guest.cli_runs = [self.failing_cli("cannot remove")]
        result = await self.connect()
        self.assertEqual(self.guest.cli_scripts(), [CLAUDE_REMOVE], "the add is never attempted after a failed remove")
        self.assertEqual(self.guest.json(CLAUDE)["mcpServers"], {"parallels": claude_entry(), "other": OTHER_SERVER})
        self.assertEqual(
            result["log"].splitlines(), [f"{CLAUDE_REMOVE_LOGGED} -> exit 1", f"falling back to editing {CLAUDE}", f"wrote {CLAUDE}"]
        )

    async def test_a_good_remove_followed_by_a_failing_add_is_finished_by_the_file_edit(self) -> None:
        self.guest.cli_installed = True
        self.guest.put(CLAUDE, claude_config(servers={"parallels": claude_entry(OLD_TOKEN), "other": OTHER_SERVER}))

        def removed(guest: Guest) -> GuestExecResult:  # `claude mcp remove` worked ...
            guest.put(CLAUDE, claude_config(servers={"other": OTHER_SERVER}))
            return guest.result()

        self.guest.cli_runs = [removed, self.failing_cli("cannot add")]  # ... and `claude mcp add` did not
        result = await self.connect()
        self.assertEqual(self.guest.cli_scripts(), [CLAUDE_REMOVE, CLAUDE_ADD])
        self.assertEqual(self.guest.json(CLAUDE)["mcpServers"], {"other": OTHER_SERVER, "parallels": claude_entry()})
        self.assertEqual(
            result["log"].splitlines(),
            [f"{CLAUDE_REMOVE_LOGGED} -> exit 0", f"{CLAUDE_ADD_LOGGED} -> exit 1", f"falling back to editing {CLAUDE}", f"wrote {CLAUDE}"],
        )

    async def test_a_failure_the_guest_explains_on_stdout_alone_is_still_a_failure(self) -> None:
        self.guest.cli_installed = True
        self.guest.cli_runs = [self.guest.result(stdout="Error: nope", returncode=2)]
        result = await self.connect()
        self.assertIn("-> exit 2", result["log"])
        self.assertEqual([path for path, _ in self.guest.writes], [CLAUDE])

    async def test_the_guests_error_text_never_reaches_the_result_when_the_fallback_works(self) -> None:
        self.guest.cli_installed = True
        self.guest.cli_runs = [self.failing_cli("boom boom boom")]
        result = await self.connect()
        self.assertNotIn("boom", json.dumps(result))

    async def test_a_failing_cli_does_not_echo_the_bearer_token(self) -> None:
        self.guest.cli_installed = True
        self.guest.cli_runs = [self.failing_cli(f"invalid header Bearer {TOKEN}")]
        with (
            mock.patch.object(connect, "config_path", return_value=None),
            mock.patch.object(connect, "config_path_candidates", return_value=[]),
        ):
            result = await self.connect()
        self.assertFalse(result["ok"])
        self.assertNotIn(TOKEN, result["message"])
        self.assertNotIn(TOKEN, result["log"])
        self.assertIn("failed in the guest", result["message"])

    async def test_a_failing_cli_with_no_file_to_fall_back_on_reports_the_guests_error(self) -> None:
        self.guest.cli_installed = True
        self.guest.cli_runs = [self.failing_cli("x" * 700)]
        # every shipped agent has a config path; this one does not
        with (
            mock.patch.object(connect, "config_path", return_value=None),
            mock.patch.object(connect, "config_path_candidates", return_value=[]),
        ):
            result = await self.connect()
        self.assertFalse(result["ok"])
        self.assertEqual(result["message"], "claude mcp add failed in the guest: " + "x" * 500, "the guest's text is trimmed to 500 characters")
        self.assertEqual(result["log"], f"{CLAUDE_ADD_LOGGED} -> exit 1")
        self.assertEqual(self.guest.writes, [])
        self.assertEqual(self.guest.exec_calls, [])
        self.assertNotIn("read", self.guest.kinds(), "with no path there is nothing to read")

    async def test_stdout_is_reported_when_stderr_is_empty(self) -> None:
        self.guest.cli_installed = True
        self.guest.cli_runs = [self.guest.result(stdout="  it did not work \n", returncode=1)]
        with (
            mock.patch.object(connect, "config_path", return_value=None),
            mock.patch.object(connect, "config_path_candidates", return_value=[]),
        ):
            result = await self.connect()
        self.assertEqual(result["message"], "claude mcp add failed in the guest: it did not work")

    async def test_removal_falls_back_to_editing_the_file_the_same_way(self) -> None:
        self.guest.cli_installed = True
        self.guest.put(CLAUDE, claude_config(servers={"parallels": claude_entry(), "other": OTHER_SERVER}))
        self.guest.cli_runs = [self.failing_cli()]
        result = await self.connect(remove=True)
        self.assertEqual(self.guest.cli_scripts(), [CLAUDE_REMOVE])
        self.assertEqual(self.guest.json(CLAUDE)["mcpServers"], {"other": OTHER_SERVER})
        self.assertEqual(result["log"], f"{CLAUDE_REMOVE_LOGGED} -> exit 1\nfalling back to editing {CLAUDE}\nwrote {CLAUDE}")
        self.assertEqual(self.guest.exec_calls, [(["chmod", "600", CLAUDE], {})])

    async def test_a_removal_the_cli_half_did_needs_no_edit(self) -> None:
        self.guest.cli_installed = True
        self.guest.put(CLAUDE, claude_config(servers={"parallels": claude_entry()}))

        def removed_then_died(guest: Guest) -> GuestExecResult:
            guest.put(CLAUDE, claude_config())
            return self.failing_cli()

        self.guest.cli_runs = [removed_then_died]
        result = await self.connect(remove=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["message"].startswith("Claude Code has no MCP server 'parallels'; nothing to remove inside the VM."))
        self.assertEqual(self.guest.writes, [])


# ================================================================================================
# connect_inside: editing the config file
# ================================================================================================


class ConnectInsideFileEditTests(InsideTestCase):
    async def test_without_the_cli_the_file_is_written_and_locked_down(self) -> None:
        result = await self.connect()
        self.assertEqual(
            result,
            {
                "ok": True,
                "message": f"Add MCP server 'parallels' to Claude Code by updating {CLAUDE} inside the VM. " + CLAUDE_NOTE,
                "log": f"wrote {CLAUDE}",
            },
        )
        self.assertEqual(self.guest.json(CLAUDE), {"mcpServers": {"parallels": claude_entry()}})
        self.assertEqual(self.guest.exec_calls, [(["chmod", "600", CLAUDE], {})])
        self.assertEqual(self.guest.kinds(), ["session", "read", "probe", "write", "exec"])

    async def test_other_settings_and_other_servers_are_kept(self) -> None:
        self.guest.put(CLAUDE, claude_config(servers={"other": OTHER_SERVER}, projects={"/x": {"allowedTools": []}}))
        await self.connect()
        written = self.guest.json(CLAUDE)
        self.assertEqual(written["mcpServers"], {"other": OTHER_SERVER, "parallels": claude_entry()})
        self.assertEqual((written["theme"], written["numStartups"], written["projects"]), ("dark", 12, {"/x": {"allowedTools": []}}))

    async def test_a_stale_token_in_the_file_is_replaced(self) -> None:
        self.guest.put(CLAUDE, claude_config(servers={"parallels": claude_entry(OLD_TOKEN)}))
        await self.connect()
        self.assertEqual(self.guest.json(CLAUDE)["mcpServers"]["parallels"], claude_entry())
        self.assertNotIn(OLD_TOKEN, self.guest.text(CLAUDE))

    async def test_a_file_that_already_has_the_entry_is_not_written_again(self) -> None:
        self.guest.put(CLAUDE, claude_config(servers={"parallels": claude_entry()}))
        result = await self.connect()
        self.assertTrue(result["message"].startswith("Claude Code already has MCP server 'parallels' configured; nothing to change inside the VM."))
        self.assertEqual(result["log"], "")
        self.assertEqual(self.guest.writes, [])
        self.assertEqual(self.guest.exec_calls, [], "no write, so no chmod either")

    async def test_the_first_inside_address_is_the_one_the_agent_is_given(self) -> None:
        self.inside_urls.return_value = ["http://10.37.129.2:7865/mcp", INSIDE_URL]
        await self.connect()
        self.assertEqual(self.guest.json(CLAUDE)["mcpServers"]["parallels"]["url"], "http://10.37.129.2:7865/mcp")
        self.assertNotIn(INSIDE_URL, self.guest.text(CLAUDE))

    async def test_a_missing_config_file_starts_a_fresh_one(self) -> None:
        self.guest.read_errors[CLAUDE] = GuestFileError(f"No such file: {CLAUDE}")  # what the real read raises for a missing file
        result = await self.connect()
        self.assertTrue(result["ok"])
        self.assertEqual(self.guest.json(CLAUDE), {"mcpServers": {"parallels": claude_entry()}})

    async def test_an_existing_alternate_file_is_updated_and_the_primary_is_not_created(self) -> None:
        json_path = "/home/dev/.config/opencode/opencode.json"
        jsonc = "/home/dev/.config/opencode/opencode.jsonc"
        self.guest.put(jsonc, '{\n  // mine\n  "mcp": {"other": {"type": "local", "command": ["uvx"], "enabled": true}}\n}\n')
        result = await self.connect("opencode")
        self.assertTrue(result["ok"], result)
        self.assertEqual([path for path, _ in self.guest.writes], [jsonc])
        self.assertNotIn(json_path, self.guest.files)
        text = self.guest.text(jsonc)
        self.assertIn("// mine", text)
        self.assertIn(INSIDE_URL, text)
        self.assertIn('"other"', text)
        self.assertIn(f"wrote {jsonc}", result["log"])

    async def test_clines_legacy_file_is_updated_when_the_shared_file_is_absent(self) -> None:
        primary = "/home/dev/.cline/data/settings/cline_mcp_settings.json"
        legacy = "/home/dev/.config/Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json"
        self.guest.put(legacy, '{"mcpServers": {"other": {"command": "uvx", "args": []}}}\n')
        result = await self.connect("cline")
        self.assertTrue(result["ok"], result)
        self.assertEqual([path for path, _ in self.guest.writes], [legacy])
        self.assertNotIn(primary, self.guest.files)
        written = self.guest.json(legacy)
        self.assertEqual(written["mcpServers"]["other"], {"command": "uvx", "args": []})
        self.assertEqual(written["mcpServers"]["parallels"]["url"], INSIDE_URL)
        self.assertIn(f"Bearer {TOKEN}", written["mcpServers"]["parallels"]["headers"]["Authorization"])

    async def test_an_unreadable_alternate_config_is_not_replaced_by_a_new_primary_file(self) -> None:
        primary = "/home/dev/.config/opencode/opencode.json"
        jsonc = "/home/dev/.config/opencode/opencode.jsonc"
        self.guest.put(jsonc, "{\n")
        self.guest.read_errors[jsonc] = GuestFileError("Permission denied")
        with self.assertRaises(RuntimeError) as ctx:
            await self.connect("opencode")
        self.assertIn(jsonc, str(ctx.exception))
        self.assertNotIn(primary, self.guest.files)
        self.assertEqual(self.guest.writes, [])

    async def test_a_failed_write_is_raised_and_nothing_is_locked_down(self) -> None:
        self.guest.write_error = GuestFileError("could not write /home/dev/.claude.json (exit 1)")
        with self.assertRaises(GuestFileError):
            await self.connect()
        self.assertEqual(self.guest.exec_calls, [])

    async def test_a_config_the_existing_file_makes_unmergeable_is_raised_not_overwritten(self) -> None:
        self.guest.put(CLAUDE, "{ this is not json")
        with self.assertRaises(ConfigError):
            await self.connect()
        self.assertEqual(self.guest.writes, [])
        self.assertEqual(self.guest.text(CLAUDE), "{ this is not json")

    async def test_a_config_the_cli_can_still_cope_with_does_not_stop_the_cli_route(self) -> None:
        self.guest.cli_installed = True
        self.guest.put(CLAUDE, "{ this is not json")
        result = await self.connect()
        self.assertTrue(result["ok"])
        self.assertEqual(self.guest.cli_scripts(), [CLAUDE_ADD], "the entry cannot be looked for, so it is added without a remove first")
        self.assertEqual(self.guest.writes, [])

    async def test_a_corrupt_config_and_a_failing_cli_raise_and_leave_the_file_alone(self) -> None:
        self.guest.cli_installed = True
        self.guest.put(CLAUDE, "{ this is not json")
        self.guest.cli_runs = [self.guest.result(stderr="boom", returncode=1)]
        with self.assertRaises(ConfigError):
            await self.connect()
        self.assertEqual(self.guest.writes, [])
        self.assertEqual(self.guest.text(CLAUDE), "{ this is not json")

    async def test_kiros_warning_about_plain_http_reaches_the_caller(self) -> None:
        result = await self.connect("kiro")
        self.assertTrue(result["ok"])
        self.assertIn("HTTPS", json.dumps(result))

    async def test_an_agent_without_a_restart_note_gets_no_trailing_space(self) -> None:
        quiet = dataclasses.replace(connect.AGENTS["cursor"], notes="")
        with mock.patch.dict(connect.AGENTS, {"cursor": quiet}):
            result = await self.connect("cursor")
        self.assertEqual(result["message"], "Add MCP server 'parallels' to Cursor by updating /home/dev/.cursor/mcp.json inside the VM.")

    async def test_every_guest_call_gets_the_resolved_uuid_not_the_name_the_caller_typed(self) -> None:
        self.guest.cli_installed = True
        self.guest.cli_runs = [self.guest.result(stderr="boom", returncode=1)]
        await self.connect(vm="Ubuntu Dev")  # exercises the session, probe, CLI, re-read, write and chmod calls
        self.assertEqual(set(self.guest.vm_args), {UBUNTU})
        self.assertGreaterEqual(len(self.guest.vm_args), 7)

    async def test_codex_gets_its_toml_file(self) -> None:
        path = "/home/dev/.codex/config.toml"
        self.guest.put(path, 'model = "gpt-5"\n\n[mcp_servers.other]\ncommand = "uvx"\n')
        result = await self.connect("codex")
        self.assertEqual(result["log"], f"wrote {path}")
        text = self.guest.text(path)
        self.assertTrue(text.startswith('model = "gpt-5"\n'), "the existing lines stay as they were")
        if tomllib:
            data = tomllib.loads(text)
            self.assertEqual(data["model"], "gpt-5")
            self.assertEqual(data["mcp_servers"]["other"], {"command": "uvx"})
            self.assertEqual(data["mcp_servers"]["parallels"], {"url": INSIDE_URL, "http_headers": {"Authorization": f"Bearer {TOKEN}"}})
        else:
            self.assertIn("[mcp_servers.parallels]", text)
            self.assertIn(TOKEN, text)
        self.assertEqual(self.guest.exec_calls, [(["chmod", "600", path], {})])

    async def test_each_popular_agent_gets_its_own_file_on_each_os(self) -> None:
        expected = {
            "linux": {
                "claude-code": "/home/dev/.claude.json",
                "codex": "/home/dev/.codex/config.toml",
                "gemini": "/home/dev/.gemini/settings.json",
                "cursor": "/home/dev/.cursor/mcp.json",
                "vscode": "/home/dev/.config/Code/User/mcp.json",
            },
            "macos": {
                "claude-code": "/Users/dev/.claude.json",
                "codex": "/Users/dev/.codex/config.toml",
                "gemini": "/Users/dev/.gemini/settings.json",
                "cursor": "/Users/dev/.cursor/mcp.json",
                "vscode": "/Users/dev/Library/Application Support/Code/User/mcp.json",
            },
            "windows": {
                "claude-code": "C:\\Users\\dev\\.claude.json",
                "codex": "C:\\Users\\dev\\.codex\\config.toml",
                "gemini": "C:\\Users\\dev\\.gemini\\settings.json",
                "cursor": "C:\\Users\\dev\\.cursor\\mcp.json",
                "vscode": "C:\\Users\\dev\\AppData\\Roaming\\Code\\User\\mcp.json",
            },
        }
        for family, paths in expected.items():
            for agent, path in paths.items():
                with self.subTest(family=family, agent=agent):
                    guest = self.use(family)
                    result = await self.connect(agent)
                    self.assertTrue(result["ok"], result)
                    self.assertEqual([written for written, _ in guest.writes], [path])
                    self.assertIn(f"by updating {path} inside the VM.", result["message"])

    async def test_every_agent_that_can_talk_http_is_set_up_with_the_url_and_the_bearer_header_on_every_os(self) -> None:
        for family in ("linux", "macos", "windows"):
            for agent, spec in sorted(connect.AGENTS.items()):
                with self.subTest(family=family, agent=agent):
                    guest = self.use(family)
                    result = await self.connect(agent)
                    path = connect.config_path(agent, family, guest.home)
                    self.assertTrue(result["ok"], result)
                    self.assertEqual([written for written, _ in guest.writes], [path])
                    written = guest.text(path)
                    self.assertIn(INSIDE_URL, written)
                    self.assertIn(f"Bearer {TOKEN}", written)
                    self.assertTrue(result["message"].startswith(f"Add MCP server 'parallels' to {spec.name} by updating {path} inside the VM."))
                    self.assertEqual(guest.cli_scripts(), [])
                    # The file holds this VM's token: locked down on Linux and macOS, left to the profile ACL on Windows.
                    self.assertEqual(guest.exec_calls, [] if family == "windows" else [(["chmod", "600", path], {})])


# ================================================================================================
# connect_inside: removing
# ================================================================================================


class ConnectInsideRemoveTests(InsideTestCase):
    def seed(self) -> None:
        self.guest.put(CLAUDE, claude_config(servers={"parallels": claude_entry(), "other": OTHER_SERVER}))

    async def test_the_cli_removes_the_entry(self) -> None:
        self.guest.cli_installed = True
        self.seed()
        result = await self.connect(remove=True)
        self.assertEqual(
            result,
            {
                "ok": True,
                "message": "Remove MCP server 'parallels' from Claude Code with `claude mcp remove` (user scope) inside the VM. " + CLAUDE_NOTE,
                "log": CLAUDE_REMOVE_LOGGED + " -> exit 0",
            },
        )
        self.assertEqual(self.guest.cli_scripts(), [CLAUDE_REMOVE])
        self.assertEqual(self.guest.writes, [])
        self.assertEqual(self.guest.exec_calls, [])

    async def test_without_the_cli_the_entry_is_cut_out_of_the_file_and_nothing_else(self) -> None:
        self.seed()
        result = await self.connect(remove=True)
        self.assertEqual(
            result,
            {
                "ok": True,
                "message": f"Remove MCP server 'parallels' from Claude Code by updating {CLAUDE} inside the VM. " + CLAUDE_NOTE,
                "log": f"wrote {CLAUDE}",
            },
        )
        written = self.guest.json(CLAUDE)
        self.assertEqual(written["mcpServers"], {"other": OTHER_SERVER})
        self.assertEqual((written["theme"], written["numStartups"]), ("dark", 12))
        self.assertNotIn(TOKEN, self.guest.text(CLAUDE), "the token leaves the guest's file")
        self.assertEqual(self.guest.exec_calls, [(["chmod", "600", CLAUDE], {})])

    async def test_removing_what_is_not_there_does_nothing(self) -> None:
        self.guest.cli_installed = True
        self.guest.put(CLAUDE, claude_config(servers={"other": OTHER_SERVER}))
        before = self.guest.files[CLAUDE]
        result = await self.connect(remove=True)
        self.assertEqual(
            result,
            {"ok": True, "message": "Claude Code has no MCP server 'parallels'; nothing to remove inside the VM. " + CLAUDE_NOTE, "log": ""},
        )
        self.assertNoChangeMade()
        self.assertEqual(self.guest.files[CLAUDE], before)

    async def test_removing_from_a_guest_with_no_config_file_does_nothing(self) -> None:
        result = await self.connect(remove=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["message"].startswith("Claude Code has no MCP server 'parallels'; nothing to remove inside the VM."))
        self.assertNoChangeMade()
        self.assertEqual(self.guest.files, {})

    async def test_removal_edits_the_alternate_file_that_already_holds_the_entry(self) -> None:
        json_path = "/home/dev/.config/opencode/opencode.json"
        jsonc = "/home/dev/.config/opencode/opencode.jsonc"
        existing = connect.merge_config(
            "opencode",
            '{\n  // mine\n  "mcp": {}\n}\n',
            DEFAULT_SERVER_NAME,
            HttpServer(url=INSIDE_URL, headers={"Authorization": f"Bearer {TOKEN}"}),
        )
        self.guest.put(jsonc, existing)
        result = await self.connect("opencode", remove=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual([path for path, _ in self.guest.writes], [jsonc])
        self.assertNotIn(json_path, self.guest.files)
        text = self.guest.text(jsonc)
        self.assertIn("// mine", text)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(INSIDE_URL, text)

    async def test_a_toml_entry_is_removed_with_the_rest_of_the_file_intact(self) -> None:
        path = "/home/dev/.codex/config.toml"
        self.guest.put(
            path,
            'model = "gpt-5"\n\n[mcp_servers.parallels]\nurl = "http://old/mcp"\n\n[mcp_servers.parallels.http_headers]\n'
            'Authorization = "Bearer old"\n\n[mcp_servers.other]\ncommand = "uvx"\n',
        )
        result = await self.connect("codex", remove=True)
        self.assertEqual(result["log"], f"wrote {path}")
        text = self.guest.text(path)
        self.assertNotIn("parallels", text)
        self.assertIn('model = "gpt-5"', text)
        self.assertIn("[mcp_servers.other]", text)
        if tomllib:
            self.assertEqual(tomllib.loads(text), {"model": "gpt-5", "mcp_servers": {"other": {"command": "uvx"}}})

    async def test_removal_on_every_os_uses_that_guests_own_path(self) -> None:
        for family in ("linux", "macos", "windows"):
            with self.subTest(family=family):
                guest = self.use(family)
                path = connect.config_path("cursor", family, guest.home)
                guest.put(path, json.dumps({"mcpServers": {"parallels": {"url": INSIDE_URL}, "other": {"command": "x"}}}, indent=2) + "\n")
                result = await self.connect("cursor", remove=True)
                self.assertTrue(result["ok"])
                self.assertEqual(guest.json(path), {"mcpServers": {"other": {"command": "x"}}})
                self.assertEqual(guest.exec_calls, [] if family == "windows" else [(["chmod", "600", path], {})])


# ================================================================================================
# connect_inside: Windows guests
# ================================================================================================


class ConnectInsideWindowsTests(InsideTestCase):
    family = "windows"

    PATH = "C:\\Users\\dev\\.claude.json"
    PS_ADD = f"claude mcp add --transport http --scope user parallels {INSIDE_URL} --header 'Authorization: Bearer {TOKEN}'"

    async def test_the_home_comes_from_the_windows_lookup_not_a_session(self) -> None:
        await self.connect()
        self.assertEqual(self.guest.kinds()[0], "windows-home")
        self.assertNotIn("session", self.guest.kinds())
        self.assertEqual(self.guest.events[1], ("read", self.PATH))

    async def test_without_the_cli_the_file_is_written_and_there_is_no_chmod(self) -> None:
        result = await self.connect()
        self.assertEqual(result["log"], f"wrote {self.PATH}")
        self.assertEqual(self.guest.json(self.PATH), {"mcpServers": {"parallels": claude_entry()}})
        self.assertEqual(self.guest.exec_calls, [], "Windows has no chmod; the profile's ACL protects the file")
        self.assertEqual(self.guest.kinds(), ["windows-home", "read", "write"], "no CLI probe on Windows")

    async def test_an_installed_cli_is_not_run_because_it_would_run_as_system(self) -> None:
        self.guest.cli_installed = True
        result = await self.connect()
        (home_lookup,) = self.guest.shell_calls  # nothing but the profile lookup runs in PowerShell
        self.assertEqual(self.guest.cli_scripts(), [])
        self.assertEqual(result["log"], f"wrote {self.PATH}")
        self.assertEqual(self.guest.json(self.PATH), {"mcpServers": {"parallels": claude_entry()}})
        self.assertEqual(self.guest.exec_calls, [])

    async def test_a_token_with_an_apostrophe_lands_in_the_file_exactly(self) -> None:
        self.use("windows", token="tok'en-0123")
        self.guest.cli_installed = True
        await self.connect()
        entry = self.guest.json(self.PATH)["mcpServers"]["parallels"]
        self.assertEqual(entry["headers"]["Authorization"], "Bearer tok'en-0123")

    async def test_the_same_apostrophe_gets_posix_quoting_on_linux(self) -> None:
        self.use("linux", token="tok'en-0123")
        self.guest.cli_installed = True
        await self.connect()
        script = self.guest.cli_scripts()[0]
        self.assertIn("'Authorization: Bearer tok'\"'\"'en-0123'", script)
        self.assertEqual(shlex.split(script)[-1], "Authorization: Bearer tok'en-0123")

    async def test_the_file_edit_needs_no_cli_and_no_chmod(self) -> None:
        self.guest.cli_installed = True
        self.guest.cli_runs = [self.guest.result(stderr="claude : The term 'claude' is not recognized", returncode=1)]
        result = await self.connect()
        self.assertEqual(result["log"], f"wrote {self.PATH}")
        self.assertEqual(self.guest.json(self.PATH), {"mcpServers": {"parallels": claude_entry()}})
        self.assertEqual(self.guest.exec_calls, [])

    async def test_appdata_based_agents_use_the_roaming_profile(self) -> None:
        path = "C:\\Users\\dev\\AppData\\Roaming\\Claude\\claude_desktop_config.json"
        result = await self.connect("claude-desktop")
        self.assertTrue(result["ok"])
        self.assertEqual([written for written, _ in self.guest.writes], [path])
        self.assertEqual(self.guest.exec_calls, [])

    async def test_a_removal_edits_the_windows_path_and_does_not_chmod(self) -> None:
        self.guest.put(self.PATH, claude_config(servers={"parallels": claude_entry(), "other": OTHER_SERVER}))
        result = await self.connect(remove=True)
        self.assertTrue(result["ok"])
        self.assertEqual(self.guest.json(self.PATH)["mcpServers"], {"other": OTHER_SERVER})
        self.assertEqual(self.guest.exec_calls, [])

    async def test_the_agent_cli_is_not_run_as_system_on_windows(self) -> None:
        self.guest.cli_installed = True
        await self.connect()
        as_system = [(script, kwargs) for script, kwargs in self.guest.shell_calls if script.startswith("claude ") and not kwargs.get("user")]
        self.assertEqual(as_system, [], "run the CLI as the signed-in user, or edit the file at the user's profile path instead")


# ================================================================================================
# connect_inside: reading the existing config (failures that must not cost the user their settings)
# ================================================================================================


class ConnectInsideExistingConfigTests(InsideTestCase):
    async def attempt(self, agent: str = "claude-code") -> None:
        """Run the setup; whether it succeeds, refuses or raises, it must leave the user's file alone."""

        try:
            await self.connect(agent)
        except AssertionError:
            raise
        except Exception:
            pass

    async def test_a_config_that_is_not_utf8_text_is_not_overwritten(self) -> None:
        original = claude_config(servers={"other": OTHER_SERVER}).encode("utf-16")
        self.guest.put(CLAUDE, original)
        await self.attempt()
        self.assertEqual(self.guest.files[CLAUDE], original)

    async def test_a_read_error_on_a_file_that_exists_does_not_lead_to_overwriting_it(self) -> None:
        original = claude_config(servers={"other": OTHER_SERVER}, oauthAccount={"emailAddress": "dev@example.com"})
        self.guest.put(CLAUDE, original)
        self.guest.read_errors[CLAUDE] = GuestFileError("unexpected output while reading /home/dev/.claude.json: ''")
        await self.attempt()
        self.assertEqual(self.guest.text(CLAUDE), original)

    async def test_a_config_larger_than_one_read_window_can_still_be_updated(self) -> None:
        big = json.loads(claude_config(servers={"other": OTHER_SERVER}))
        big["history"] = ["x" * 99 for _ in range(3000)]
        original = json.dumps(big, indent=2) + "\n"
        self.assertGreater(len(original), DEFAULT_READ_BYTES)
        self.guest.put(CLAUDE, original)
        result = await self.connect()
        self.assertTrue(result["ok"])
        written = self.guest.json(CLAUDE)
        self.assertEqual(written["mcpServers"], {"other": OTHER_SERVER, "parallels": claude_entry()})
        self.assertEqual(written["history"], big["history"])


# ================================================================================================
# The Mac side: connect_host, host_server, list_host_agents
# ================================================================================================


class HostTestCase(unittest.IsolatedAsyncioTestCase):
    """The Mac side with its home in a temp dir.  ``find_cli`` finds no agent CLI and the launcher is a fixed path, so
    nothing depends on what is installed on the machine running the tests (and no process can be started)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="pmcp-test-agents-host-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        env = mock.patch.dict(
            os.environ,
            {"HOME": str(self.home), "PARALLELS_MCP_HOME": str(self.tmp / "state"), "PARALLELS_MCP_NO_ELICIT": "1",
             "PARALLELS_MCP_KEYCHAIN": str(self.tmp / "never-created.keychain-db")},
        )
        env.start()
        self.addCleanup(env.stop)
        for var in CONFIG_ENV:
            os.environ.pop(var, None)
        # If this ever fails the Mac's real home is in play: stop before any config is read or written.
        self.assertEqual(str(Path.home()), str(self.home), "Path.home() must be the temp home")
        forbid_real_processes(self)
        self.find_cli = self.start(mock.patch.object(connect, "find_cli", autospec=True, return_value=None))
        self.cli_command = self.start(
            mock.patch("parallels_mcp.daemon.cli_command", autospec=True, return_value=["/opt/pp/parallels-pro-mcp"])
        )

    def start(self, patcher: Any) -> Any:
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def put(self, relative: str, content: str) -> Path:
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path


class PlannedHostTestCase(HostTestCase):
    """Also stubs ``connect.apply_plan``: the tests look at the plan connect_host hands over instead of applying it."""

    def setUp(self) -> None:
        super().setUp()
        self.apply_plan = self.start(mock.patch.object(connect, "apply_plan", autospec=True, return_value="applied"))

    def plan(self) -> Any:
        self.apply_plan.assert_awaited_once()
        return self.apply_plan.await_args.args[0]


class HostServerTests(HostTestCase):
    def test_the_server_is_this_installs_launcher_with_no_environment(self) -> None:
        self.assertEqual(agents.host_server(), StdioServer(command="/opt/pp/parallels-pro-mcp", args=[], env={}))

    def test_a_launcher_made_of_several_words_is_split_into_command_and_args(self) -> None:
        self.cli_command.return_value = ["/usr/bin/python3", "-m", "parallels_mcp"]
        self.assertEqual(agents.host_server(), StdioServer(command="/usr/bin/python3", args=["-m", "parallels_mcp"], env={}))


class ConnectHostTests(PlannedHostTestCase):
    async def test_an_unknown_agent_is_refused_and_nothing_is_probed_or_applied(self) -> None:
        result = await agents.connect_host("emacs")
        self.assertEqual(result, {"ok": False, "message": f"Unknown agent 'emacs'. Known: {', '.join(sorted(connect.AGENTS))}"})
        self.apply_plan.assert_not_awaited()
        self.find_cli.assert_not_called()

    async def test_with_the_cli_installed_the_cli_registers_the_stdio_server(self) -> None:
        self.find_cli.return_value = "/opt/homebrew/bin/claude"
        result = await agents.connect_host("claude-code")
        self.assertEqual(self.find_cli.call_args.args[:2], ("claude", None))
        plan = self.plan()
        self.assertEqual(
            [command.argv for command in plan.commands],
            [["claude", "mcp", "add", "--transport", "stdio", "--scope", "user", "parallels", "--", "/opt/pp/parallels-pro-mcp"]],
        )
        self.assertEqual([edit.path for edit in plan.edits], [str(self.home / ".claude.json")], "the file edit is the fallback apply_plan uses")
        self.assertEqual(plan.server, StdioServer("/opt/pp/parallels-pro-mcp", []))
        self.assertEqual(result, {"ok": True, "message": plan.summary + " " + connect.AGENTS["claude-code"].notes, "detail": "applied"})

    async def test_without_the_cli_only_the_config_file_in_the_users_home_is_edited(self) -> None:
        await agents.connect_host("claude-code")
        plan = self.plan()
        self.assertEqual(plan.commands, [])
        (edit,) = plan.edits
        self.assertEqual(edit.path, str(self.home / ".claude.json"))
        self.assertEqual(
            json.loads(edit.content),
            {"mcpServers": {"parallels": {"type": "stdio", "command": "/opt/pp/parallels-pro-mcp", "args": [], "env": {}}}},
        )
        self.assertFalse((self.home / ".claude.json").exists(), "planning never writes; apply_plan does")

    async def test_an_agent_without_a_cli_is_never_looked_for(self) -> None:
        await agents.connect_host("cursor")
        self.find_cli.assert_not_called()
        plan = self.plan()
        self.assertEqual([edit.path for edit in plan.edits], [str(self.home / ".cursor" / "mcp.json")])
        self.assertEqual(
            json.loads(plan.edits[0].content), {"mcpServers": {"parallels": {"command": "/opt/pp/parallels-pro-mcp", "args": [], "env": {}}}}
        )

    async def test_the_launcher_command_is_split_into_command_and_args_in_the_plan(self) -> None:
        self.cli_command.return_value = ["/usr/bin/python3", "-m", "parallels_mcp"]
        await agents.connect_host("cursor")
        entry = json.loads(self.plan().edits[0].content)["mcpServers"]["parallels"]
        self.assertEqual((entry["command"], entry["args"]), ("/usr/bin/python3", ["-m", "parallels_mcp"]))

    async def test_an_existing_config_is_merged_not_replaced(self) -> None:
        original = claude_config(servers={"other": OTHER_SERVER}, projects={"/x": {}})
        path = self.put(".claude.json", original)
        await agents.connect_host("claude-code")
        (edit,) = self.plan().edits
        merged = json.loads(edit.content)
        self.assertEqual(merged["mcpServers"]["other"], OTHER_SERVER)
        self.assertEqual((merged["theme"], merged["projects"]), ("dark", {"/x": {}}))
        self.assertEqual(merged["mcpServers"]["parallels"]["command"], "/opt/pp/parallels-pro-mcp")
        self.assertEqual(path.read_text(encoding="utf-8"), original, "connect_host itself never writes")

    async def test_an_entry_that_is_already_there_is_a_no_op_plan(self) -> None:
        entry = {"type": "stdio", "command": "/opt/pp/parallels-pro-mcp", "args": [], "env": {}}
        self.put(".claude.json", claude_config(servers={"parallels": entry}))
        self.find_cli.return_value = "/opt/homebrew/bin/claude"
        result = await agents.connect_host("claude-code")
        plan = self.plan()
        self.assertEqual((plan.commands, plan.edits), ([], []))
        self.assertTrue(result["ok"])
        self.assertTrue(result["message"].startswith("Claude Code already has MCP server 'parallels' configured; nothing to change"))

    async def test_the_message_carries_the_agents_restart_note(self) -> None:
        result = await agents.connect_host("cursor")
        self.assertTrue(result["message"].endswith(" " + connect.AGENTS["cursor"].notes))

    async def test_removing_with_the_cli(self) -> None:
        self.find_cli.return_value = "/opt/homebrew/bin/claude"
        self.put(".claude.json", claude_config(servers={"parallels": {"type": "stdio", "command": "x"}, "other": OTHER_SERVER}))
        result = await agents.connect_host("claude-code", remove=True)
        plan = self.plan()
        self.assertEqual(plan.action, "disconnect")
        self.assertEqual([command.argv for command in plan.commands], [["claude", "mcp", "remove", "--scope", "user", "parallels"]])
        self.assertTrue(result["message"].startswith("Remove MCP server 'parallels' from Claude Code with `claude mcp remove`"))

    async def test_removing_without_the_cli_cuts_the_entry_out_of_the_file(self) -> None:
        self.put(".claude.json", claude_config(servers={"parallels": {"type": "stdio", "command": "x"}, "other": OTHER_SERVER}))
        await agents.connect_host("claude-code", remove=True)
        plan = self.plan()
        self.assertEqual(plan.commands, [])
        (edit,) = plan.edits
        self.assertEqual(json.loads(edit.content)["mcpServers"], {"other": OTHER_SERVER})

    async def test_removing_what_is_not_configured_is_a_no_op_plan(self) -> None:
        result = await agents.connect_host("cursor", remove=True)
        plan = self.plan()
        self.assertEqual((plan.commands, plan.edits), ([], []))
        self.assertTrue(result["ok"])
        self.assertTrue(result["message"].startswith("Cursor has no MCP server 'parallels'; nothing to remove"))

    async def test_a_failing_apply_is_reported_not_raised(self) -> None:
        for error in (ConnectError("`claude mcp add` failed (exit 1): nope"), OSError("disk full")):
            with self.subTest(error=error):
                self.apply_plan.reset_mock()
                self.apply_plan.side_effect = error
                result = await agents.connect_host("cursor")
                plan = self.apply_plan.await_args.args[0]
                self.assertEqual(result, {"ok": False, "message": f"{plan.summary} failed: {error}"})

    async def test_an_unmergeable_existing_file_is_raised_by_the_planner_before_anything_is_applied(self) -> None:
        self.put(".cursor/mcp.json", "{ nope")
        with self.assertRaises(ConfigError):
            await agents.connect_host("cursor")
        self.apply_plan.assert_not_awaited()

    async def test_an_environment_override_of_the_config_location_is_honoured(self) -> None:
        elsewhere = self.tmp / "codex-home"
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(elsewhere)}):
            await agents.connect_host("codex")
        (edit,) = self.plan().edits
        self.assertEqual(edit.path, str(elsewhere / "config.toml"))

    async def test_the_cli_probe_looks_in_the_users_home_not_the_real_one(self) -> None:
        for agent in ("claude-code", "codex", "gemini"):
            with self.subTest(agent=agent):
                self.find_cli.reset_mock()
                await agents.connect_host(agent)
                self.find_cli.assert_called_once()
                cli, home = self.find_cli.call_args.args[:2]
                # None means "the real home" (Path.home(), here the temp home), which keeps CODEX_HOME & co working.
                self.assertEqual((cli, home), (connect.AGENTS[agent].cli, None))
                self.assertEqual(str(Path.home()), str(self.home))


class ConnectHostEndToEndTests(HostTestCase):
    """The same calls with the real ``apply_plan``: it writes into the temp home, and starts no process because no CLI is found."""

    async def test_a_new_config_is_written_privately_and_a_second_run_changes_nothing(self) -> None:
        path = self.home / ".cursor" / "mcp.json"
        first = await agents.connect_host("cursor")
        self.assertTrue(first["ok"], first)
        self.assertTrue(first["detail"].startswith("Add MCP server 'parallels' to Cursor by updating "), first["detail"])
        self.assertTrue(first["detail"].endswith(f": updated {path}"), first["detail"])
        self.assertEqual(
            json.loads(path.read_text(encoding="utf-8")),
            {"mcpServers": {"parallels": {"command": "/opt/pp/parallels-pro-mcp", "args": [], "env": {}}}},
        )
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, "a new file may hold a token, so it is private")
        second = await agents.connect_host("cursor")
        self.assertEqual(second["detail"], "Cursor already has MCP server 'parallels' configured; nothing to change")

    async def test_an_existing_config_is_merged_on_disk_and_the_previous_version_is_kept(self) -> None:
        original = claude_config(servers={"other": OTHER_SERVER})
        path = self.put(".claude.json", original)
        os.chmod(path, 0o640)
        result = await agents.connect_host("claude-code")
        self.assertTrue(result["ok"], result)
        merged = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(merged["mcpServers"]["other"], OTHER_SERVER)
        self.assertEqual(merged["mcpServers"]["parallels"]["command"], "/opt/pp/parallels-pro-mcp")
        self.assertEqual(Path(str(path) + ".bak").read_text(encoding="utf-8"), original)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640, "an existing file keeps its mode")

    async def test_removing_cuts_the_entry_out_on_disk(self) -> None:
        path = self.put(".claude.json", claude_config(servers={"parallels": {"type": "stdio", "command": "x"}, "other": OTHER_SERVER}))
        result = await agents.connect_host("claude-code", remove=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["mcpServers"], {"other": OTHER_SERVER})

    async def test_nothing_outside_the_temp_home_is_created(self) -> None:
        await agents.connect_host("cursor")
        await agents.connect_host("codex")
        created = {str(p.relative_to(self.home)) for p in self.home.rglob("*") if p.is_file()}
        self.assertEqual(created, {".cursor/mcp.json", ".codex/config.toml"})


class ListHostAgentsTests(HostTestCase):
    def test_every_row_says_whether_the_agent_can_run_inside_a_vm(self) -> None:
        rows = [
            {"id": "claude-code", "name": "Claude Code", "detected": True},
            {"id": "stdio-only", "detected": False},
            {"id": "mystery"},
            {"name": "a row with no id"},
        ]
        stdio_only = AgentSpec("stdio-only", "Stdio Only", True, False, "https://example.com", "n/a")
        with mock.patch.dict(connect.AGENTS, {"stdio-only": stdio_only}):
            with mock.patch.object(connect, "detect_agents", autospec=True, return_value=rows) as detect:
                result = agents.list_host_agents()
        detect.assert_called_once_with(None)
        self.assertEqual(
            result,
            [
                {"id": "claude-code", "name": "Claude Code", "detected": True, "supports_inside": True},
                {"id": "stdio-only", "detected": False, "supports_inside": False},
                {"id": "mystery", "supports_inside": False},
                {"name": "a row with no id", "supports_inside": False},
            ],
        )
        self.assertEqual(rows[0], {"id": "claude-code", "name": "Claude Code", "detected": True}, "the rows detect_agents returned are copied, not edited")

    def test_against_a_real_directory_tree_nothing_outside_the_temp_home_is_consulted(self) -> None:
        self.put(".codex/config.toml", '[mcp_servers.parallels]\ncommand = "x"\n')
        self.put(".claude.json", claude_config(servers={"other": OTHER_SERVER}))
        real_detect = connect.detect_agents
        # No CLI directories and no /Applications: only the temp home decides what is detected.
        with mock.patch.object(connect, "detect_agents", side_effect=lambda *a, **kw: real_detect(*a, search_dirs=[], applications_dirs=[], **kw)):
            result = agents.list_host_agents()
        rows = {row["id"]: row for row in result}
        self.assertEqual(list(rows), list(connect.AGENTS), "one row per known agent, in the registry's order")
        for agent_id, row in rows.items():
            with self.subTest(agent=agent_id):
                self.assertTrue(row["supports_inside"])
                self.assertEqual(row["name"], connect.AGENTS[agent_id].name)
                self.assertEqual(row["notes"], connect.AGENTS[agent_id].notes)
                self.assertIsNone(row["cli"])
                self.assertTrue(row["config_path"].startswith(str(self.home)), row["config_path"])
        self.assertEqual((rows["codex"]["detected"], rows["codex"]["configured"]), (True, True))
        self.assertEqual(rows["codex"]["config_path"], str(self.home / ".codex" / "config.toml"))
        self.assertEqual((rows["claude-code"]["detected"], rows["claude-code"]["configured"]), (True, False))
        self.assertEqual(rows["claude-code"]["config_path"], str(self.home / ".claude.json"))
        self.assertEqual((rows["cursor"]["detected"], rows["cursor"]["configured"]), (False, False))
        self.assertEqual(rows["cursor"]["config_path"], str(self.home / ".cursor" / "mcp.json"), "where it would be created")

    @unittest.skipIf(sys.platform == "win32", "XDG_CONFIG_HOME applies on macOS and Linux")
    def test_xdg_config_home_is_where_devin_opencode_and_zed_live(self) -> None:
        xdg = self.tmp / "xdg"
        (xdg / "zed").mkdir(parents=True)
        (xdg / "devin").mkdir()
        (xdg / "opencode").mkdir()
        real_detect = connect.detect_agents
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
            with mock.patch.object(
                connect, "detect_agents", side_effect=lambda *a, **kw: real_detect(*a, search_dirs=[], applications_dirs=[], **kw)
            ):
                rows = {row["id"]: row for row in agents.list_host_agents()}
        self.assertEqual(rows["zed"]["config_path"], str(xdg / "zed" / "settings.json"))
        self.assertTrue(rows["zed"]["detected"])
        self.assertEqual(rows["devin"]["config_path"], str(xdg / "devin" / "mcp_config.json"))
        self.assertTrue(rows["devin"]["detected"])
        self.assertEqual(rows["opencode"]["config_path"], str(xdg / "opencode" / "opencode.json"))
        self.assertTrue(rows["opencode"]["detected"])
        self.assertFalse(rows["cursor"]["detected"])
        self.assertTrue(rows["cursor"]["config_path"].startswith(str(self.home)))

    def test_an_environment_override_of_the_config_location_is_reflected_in_the_row(self) -> None:
        elsewhere = self.tmp / "codex-home"
        elsewhere.mkdir()
        (elsewhere / "config.toml").write_text('[mcp_servers.parallels]\ncommand = "x"\n', encoding="utf-8")
        real_detect = connect.detect_agents
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(elsewhere)}):
            with mock.patch.object(connect, "detect_agents", side_effect=lambda *a, **kw: real_detect(*a, search_dirs=[], applications_dirs=[], **kw)):
                rows = {row["id"]: row for row in agents.list_host_agents()}
        self.assertEqual(rows["codex"]["config_path"], str(elsewhere / "config.toml"))
        self.assertTrue(rows["codex"]["configured"])


if __name__ == "__main__":
    unittest.main()
