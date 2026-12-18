"""The native app's control API, driven through Starlette's test client with fake services."""

import atexit
import importlib.util
import json
import logging
import os
import shutil
import tempfile
import unittest
import warnings
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-controlapi-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
# Safety net: if anything here ever ran `security` by accident it would hit this missing file, not the login keychain.
os.environ.setdefault("PARALLELS_MCP_KEYCHAIN", os.path.join(_HOME, "never-created.keychain-db"))
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import control_api, notes  # noqa: E402
from parallels_mcp.audit import ActivityLog  # noqa: E402
from parallels_mcp.computer import Geometry, Shot  # noqa: E402
from parallels_mcp.connect import DEFAULT_SERVER_NAME  # noqa: E402
from parallels_mcp.control_api import POLICY_FIELDS, VM_AGENT_FIELDS  # noqa: E402
from parallels_mcp.paths import daemon_info_path  # noqa: E402
from parallels_mcp.policy import AgentControlError, PolicyStore  # noqa: E402
from parallels_mcp.snapshots import Snapshot  # noqa: E402
from parallels_mcp.vm import VmService  # noqa: E402

HAS_TESTCLIENT = bool(importlib.util.find_spec("httpx2") or importlib.util.find_spec("httpx"))
SKIP_REASON = "starlette's TestClient needs httpx2 (or httpx), which is not installed"

UBUNTU = "11111111-1111-1111-1111-111111111111"
WINDOWS = "22222222-2222-2222-2222-222222222222"
PASSWORD = "hunter2-very-secret"
ROWS = [
    {"uuid": "{" + UBUNTU + "}", "name": "Ubuntu Dev", "status": "running"},
    {"uuid": "{" + WINDOWS + "}", "name": "Windows 11", "status": "stopped"},
]


# ------------------------------------------------------------------------------------------------ fakes


class FakeVmRunner:
    """``prlctl list`` for the VM service; ``states`` decides what ``list -i`` reports per VM."""

    def __init__(self) -> None:
        self.states = {UBUNTU: "running", WINDOWS: "stopped"}

    async def __call__(self, *args: str, timeout: float) -> Any:
        if args == ("list", "-a", "-j"):
            return ROWS
        if args[:3] == ("list", "-i", "-j"):
            uuid = args[3]
            name = "Ubuntu Dev" if uuid == UBUNTU else "Windows 11"
            return [{"ID": "{" + uuid + "}", "Name": name, "State": self.states[uuid], "OS": "ubuntu"}]
        raise AssertionError(args)


class FakeLifecycle:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.error: Exception | None = None

    async def _do(self, name: str, uuid: str, **kwargs: Any) -> Any:
        self.calls.append((name, uuid, kwargs))
        if self.error:
            raise self.error
        return SimpleNamespace(message=f"{name} done")

    async def ensure_running(self, uuid: str) -> Any:
        return await self._do("start", uuid)

    async def stop(self, uuid: str, force: bool = False) -> Any:
        return await self._do("kill" if force else "stop", uuid, force=force)

    async def suspend(self, uuid: str) -> Any:
        return await self._do("suspend", uuid)

    async def resume(self, uuid: str) -> Any:
        return await self._do("resume", uuid)

    async def restart(self, uuid: str) -> Any:
        return await self._do("restart", uuid)

    async def pause(self, uuid: str) -> Any:
        return await self._do("pause", uuid)

    @property
    def names(self) -> list[str]:
        return [name for name, _, _ in self.calls]


class FakeSnapshots:
    def __init__(self) -> None:
        self.items = [
            Snapshot(id="s1", name="Clean install", date="2026-01-01 10:00:00", state="poweroff", current=False, parent_id=None),
            Snapshot(id="s2", name="Before upgrade", date="2026-02-01 10:00:00", state="running", current=True, parent_id="s1"),
        ]
        self.calls: list[tuple[str, tuple]] = []
        self.error: Exception | None = None

    async def list(self, uuid: str) -> list[Snapshot]:
        self.calls.append(("list", (uuid,)))
        return self.items

    async def create(self, uuid: str, name: str, description: str | None = None) -> Any:
        self.calls.append(("create", (uuid, name, description)))
        if self.error:
            raise self.error
        return SimpleNamespace(message=f"created {name}", snapshot_id="s3")

    async def delete(self, uuid: str, snapshot: str) -> Any:
        self.calls.append(("delete", (uuid, snapshot)))
        if self.error:
            raise self.error
        return SimpleNamespace(message=f"deleted {snapshot}")

    async def revert(self, uuid: str, snapshot: str) -> Any:
        self.calls.append(("revert", (uuid, snapshot)))
        if self.error:
            raise self.error
        return SimpleNamespace(message=f"reverted to {snapshot}")


class FakeComputer:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error: Exception | None = None
        self.shot = Shot(b"\xff\xd8JPEGDATA", "image/jpeg", Geometry(1920, 1080, 960, 540), None, (960, 540), 0.0)

    async def screenshot(self, uuid: str, **kwargs: Any) -> Shot:
        self.calls.append({"uuid": uuid, **kwargs})
        if self.error:
            raise self.error
        return self.shot


class FakeNative:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: Exception | None = None

    async def call(self, op: str, **kwargs: Any) -> Any:
        self.calls.append((op, kwargs))
        if self.error:
            raise self.error
        return None, b""

    async def close(self) -> None:
        return None


def forbid_real_processes(testcase: unittest.TestCase) -> None:
    """Safety net: starting any real process (prlctl, prlsrvctl, osascript, security, ...) fails the test loudly."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"a test started a real process: {args[:1]!r}")

    for target in ("subprocess.run", "subprocess.Popen", "asyncio.create_subprocess_exec", "asyncio.create_subprocess_shell", "os.system"):
        patcher = mock.patch(target, side_effect=refuse)
        patcher.start()
        testcase.addCleanup(patcher.stop)


@unittest.skipUnless(HAS_TESTCLIENT, SKIP_REASON)
class ApiTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._quieted = {name: logging.getLogger(name).level for name in ("httpx", "httpx2", "httpcore", "httpcore2")}
        for name in cls._quieted:
            logging.getLogger(name).setLevel(logging.WARNING)

    @classmethod
    def tearDownClass(cls) -> None:
        for name, level in cls._quieted.items():
            logging.getLogger(name).setLevel(level)

    def setUp(self) -> None:
        from starlette.applications import Starlette
        from starlette.testclient import TestClient

        self.home = Path(tempfile.mkdtemp(prefix="pmcp-test-controlapi-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = mock.patch.dict(
            os.environ,
            {"PARALLELS_MCP_HOME": str(self.home / "state"), "PARALLELS_MCP_NO_ELICIT": "1",
             "PARALLELS_MCP_KEYCHAIN": str(self.home / "never-created.keychain-db")},
        )
        env.start()
        self.addCleanup(env.stop)
        self.runner = FakeVmRunner()
        self.policy = PolicyStore()
        self.log = ActivityLog()
        self.lifecycle = FakeLifecycle()
        self.snapshots = FakeSnapshots()
        self.computer = FakeComputer()
        self.native = FakeNative()
        self.guest = SimpleNamespace(name="guest-service")
        self.services = SimpleNamespace(
            vms=VmService(self.runner), policy=self.policy, log=self.log, lifecycle=self.lifecycle, snapshots=self.snapshots,
            computer=self.computer, native=self.native, guest=self.guest,
        )
        forbid_real_processes(self)
        for patcher in (
            mock.patch("parallels_mcp.services.get_services", return_value=self.services),
            mock.patch("parallels_mcp.daemon.parallels_host_networks", return_value=[]),  # would run prlsrvctl
            mock.patch.object(control_api.secrets, "get_password", new=mock.AsyncMock(return_value=None)),
            mock.patch.object(control_api.secrets, "set_password", new=mock.AsyncMock(return_value=None)),
            mock.patch.object(control_api.secrets, "delete_password", new=mock.AsyncMock(return_value=True)),
            mock.patch.object(control_api.secrets, "has_password", new=mock.AsyncMock(return_value=False)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.secrets = control_api.secrets
        app = Starlette(routes=control_api.routes())
        self.client = TestClient(app, base_url="http://127.0.0.1:7865", raise_server_exceptions=False)

    def events(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.log.read(**kwargs)

    def put_events(self, events: list[dict[str, Any]]) -> None:
        self.log.path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")


def event(ts: str, vm: str | None = None, name: str | None = None, summary: str = "x") -> dict[str, Any]:
    return {"ts": ts, "session": "abcd1234", "pid": 1, "source": "mac", "client": "claude-code", "vm": vm, "vm_name": name,
            "action": "vm_click", "summary": summary, "ok": True}


# ================================================================================================
# Routing and errors
# ================================================================================================


class RoutesTests(unittest.TestCase):
    def test_the_route_table_matches_the_documented_api(self) -> None:
        table = {(r.path, tuple(sorted(r.methods - {"HEAD"}))) for r in control_api.routes()}
        self.assertEqual(
            table,
            {
                ("/api/status", ("GET",)),
                ("/api/policy", ("POST",)),
                ("/api/vms/{uuid}/agent", ("POST",)),
                ("/api/vms/{uuid}/power", ("POST",)),
                ("/api/vms/{uuid}/screen", ("GET",)),
                ("/api/vms/{uuid}/snapshots", ("GET", "POST")),
                ("/api/vms/{uuid}/snapshots/{snap}/revert", ("POST",)),
                ("/api/vms/{uuid}/snapshots/{snap}", ("DELETE",)),
                ("/api/vms/{uuid}/inside", ("GET",)),
                ("/api/vms/{uuid}/inside/rotate", ("POST",)),
                ("/api/vms/{uuid}/inside/setup", ("POST",)),
                ("/api/vms/{uuid}/password", ("DELETE", "GET", "POST")),
                ("/api/activity", ("GET",)),
                ("/api/agents", ("GET",)),
                ("/api/agents/{agent}/connect", ("POST",)),
                ("/api/agents/{agent}/disconnect", ("POST",)),
                ("/api/doctor", ("GET",)),
            },
        )

    def test_the_field_lists_match_the_documented_types(self) -> None:
        self.assertEqual(
            POLICY_FIELDS,
            {"manage_all_vms", "agents_paused", "default_agent_control", "show_menu_bar", "notify_on_agent_start",
             "screenshot_max_width", "screenshot_max_height", "daemon_port"},
        )
        self.assertEqual(
            VM_AGENT_FIELDS,
            {"agent_control", "paused", "admin_exec", "inside_agent", "inside_self_manage", "auto_checkpoint", "confirm_destructive"},
        )


class ErrorHandlingTests(ApiTestCase):
    def test_wrong_methods_are_rejected(self) -> None:
        self.assertEqual(self.client.get("/api/policy").status_code, 405)
        self.assertEqual(self.client.post(f"/api/vms/{UBUNTU}/screen").status_code, 405)
        self.assertEqual(self.client.put(f"/api/vms/{UBUNTU}/password", json={}).status_code, 405)

    def test_unknown_paths_are_404(self) -> None:
        self.assertEqual(self.client.get("/api/nothing").status_code, 404)

    def test_an_unknown_vm_is_a_404_that_lists_the_registered_ones(self) -> None:
        response = self.client.post("/api/vms/Nope/agent", json={"paused": True})
        self.assertEqual(response.status_code, 404)
        self.assertIn("Registered VMs", response.json()["error"])
        self.assertIn("Ubuntu Dev", response.json()["error"])

    def test_a_vm_may_be_named_by_uuid_with_braces_case_or_name(self) -> None:
        for ident in (UBUNTU, "{" + UBUNTU + "}", UBUNTU.upper(), "Ubuntu Dev"):
            with self.subTest(ident=ident):
                self.assertEqual(self.client.post(f"/api/vms/{ident}/agent", json={"paused": False}).status_code, 200)
        self.assertEqual(list(self.policy.load().vms), [UBUNTU])

    def test_an_unexpected_error_becomes_a_500_not_a_crash(self) -> None:
        self.lifecycle.error = RuntimeError("prlctl exploded")
        response = self.client.post(f"/api/vms/{UBUNTU}/power", json={"action": "start"})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"error": "prlctl exploded"})

    def test_bodies_must_be_json_objects(self) -> None:
        for raw, needle in ((b"{broken", "invalid JSON body"), (b"[1, 2]", "body must be a JSON object"), (b'"text"', "body must be a JSON object"),
                            (b"42", "body must be a JSON object"), (b"null", "body must be a JSON object")):
            with self.subTest(raw=raw):
                response = self.client.post("/api/policy", content=raw, headers={"content-type": "application/json"})
                self.assertEqual(response.status_code, 400)
                self.assertIn(needle, response.json()["error"])

    def test_an_empty_body_is_an_empty_object(self) -> None:
        self.assertEqual(self.client.post("/api/policy", content=b"").status_code, 200)


# ================================================================================================
# Policy
# ================================================================================================


class PolicyEndpointTests(ApiTestCase):
    def post(self, **body: Any):
        return self.client.post("/api/policy", json=body)

    def test_a_subset_of_settings_is_applied_and_the_policy_is_returned(self) -> None:
        response = self.post(manage_all_vms=True, daemon_port=9000)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIs(data["manage_all_vms"], True)
        self.assertEqual(data["daemon_port"], 9000)
        self.assertIs(data["agents_paused"], False, "everything not mentioned is untouched")
        self.assertNotIn("vms", data, "VM entries (and their tokens) never leave through this endpoint")
        policy = self.policy.load()
        self.assertTrue(policy.manage_all_vms)
        self.assertEqual(policy.daemon_port, 9000)

    def test_every_documented_field_can_be_set(self) -> None:
        body = {"manage_all_vms": True, "agents_paused": True, "default_agent_control": False, "show_menu_bar": False,
                "notify_on_agent_start": False, "screenshot_max_width": 800, "screenshot_max_height": 500, "daemon_port": 7000}
        response = self.post(**body)
        self.assertEqual(response.status_code, 200)
        for key, value in body.items():
            self.assertEqual(response.json()[key], value, key)
            self.assertEqual(getattr(self.policy.load(), key), value, key)

    def test_the_response_has_the_documented_shape(self) -> None:
        data = self.post().json()
        self.assertEqual(
            set(data),
            {"version", "manage_all_vms", "agents_paused", "default_agent_control", "show_menu_bar", "notify_on_agent_start",
             "daemon_port", "screenshot_max_width", "screenshot_max_height", "auto_checkpoint_keep"},
        )

    def test_unknown_fields_are_rejected_together_and_nothing_is_applied(self) -> None:
        response = self.post(manage_all_vms=True, zzz=1, vms={}, version=2, token="x")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "unknown policy fields: token, version, vms, zzz")
        self.assertFalse(self.policy.load().manage_all_vms)
        self.assertEqual(self.events(), [])

    def test_wrongly_typed_values_are_rejected(self) -> None:
        for body in ({"manage_all_vms": "banana"}, {"daemon_port": "abc"}, {"screenshot_max_width": []}, {"agents_paused": None}, {"show_menu_bar": {}}):
            with self.subTest(body=body):
                response = self.client.post("/api/policy", json=body)
                self.assertEqual(response.status_code, 400)
                self.assertIn(next(iter(body)), response.json()["error"])
        self.assertEqual(self.policy.load().daemon_port, 7865)

    def test_a_change_is_written_to_the_activity_log_as_the_user(self) -> None:
        self.post(manage_all_vms=True)
        (entry,) = self.events()
        self.assertEqual((entry["source"], entry["client"], entry["action"], entry["ok"]), ("user", "app", "app", True))
        self.assertEqual(entry["summary"], "Settings: manage_all_vms=True")

    def test_pausing_all_agents_takes_effect_immediately(self) -> None:
        self.policy.check(__import__("parallels_mcp.policy", fromlist=["MAC"]).MAC, UBUNTU, "screen")
        self.post(agents_paused=True)
        with self.assertRaisesRegex(AgentControlError, "paused all agents"):
            self.policy.check(__import__("parallels_mcp.policy", fromlist=["MAC"]).MAC, UBUNTU, "screen")

    def test_vm_entries_survive_a_settings_change(self) -> None:
        self.policy.update_vm(UBUNTU, name="Ubuntu Dev", paused=True)
        self.post(daemon_port=9100)
        self.assertTrue(self.policy.load().vm(UBUNTU).paused)

    def test_an_empty_update_changes_nothing(self) -> None:
        before = self.policy.load()
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.policy.load(), before)

    def test_values_that_are_accepted_as_booleans_and_numbers_are_stored_as_such(self) -> None:
        # Fixed: the body used to be type-checked but then applied raw, so "false" or "9000" were stored (and echoed) as strings.
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            response = self.post(manage_all_vms="false", daemon_port="9000", screenshot_max_width=640.0, agents_paused="yes", show_menu_bar=0)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIs(data["manage_all_vms"], False)
        self.assertIs(data["agents_paused"], True)
        self.assertIs(data["show_menu_bar"], False)
        self.assertEqual((data["daemon_port"], data["screenshot_max_width"]), (9000, 640))
        self.assertIsInstance(data["daemon_port"], int)
        self.assertIsInstance(data["screenshot_max_width"], int)
        on_disk = json.loads(self.policy.path.read_text(encoding="utf-8"))
        self.assertIs(on_disk["manage_all_vms"], False)
        self.assertIsInstance(on_disk["daemon_port"], int)
        self.assertEqual([str(w.message) for w in caught if "serializer" in str(w.message)], [], "no pydantic serializer warnings")
        self.assertEqual(
            self.events()[-1]["summary"],
            "Settings: manage_all_vms=False, daemon_port=9000, screenshot_max_width=640, agents_paused=True, show_menu_bar=False",
            "the log shows the values that were stored",
        )

    def test_the_daemon_port_must_be_an_unprivileged_port(self) -> None:
        for port in (0, -1, 80, 1023, 65536, 99999):
            with self.subTest(port=port):
                response = self.post(daemon_port=port)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], "daemon_port must be between 1024 and 65535")
        self.assertEqual(self.policy.load().daemon_port, 7865)
        for port in (1024, 7865, 65535, "8080"):
            with self.subTest(port=port):
                self.assertEqual(self.post(daemon_port=port).status_code, 200)
                self.assertEqual(self.policy.load().daemon_port, int(port))

    def test_screenshot_sizes_must_be_between_200_and_4096(self) -> None:
        for field in ("screenshot_max_width", "screenshot_max_height"):
            for value in (0, 199, 4097, 100000, -5):
                with self.subTest(field=field, value=value):
                    response = self.post(**{field: value})
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json()["error"], f"{field} must be between 200 and 4096")
            for value in (200, 1280, 4096, "800"):
                with self.subTest(field=field, ok=value):
                    self.assertEqual(self.post(**{field: value}).status_code, 200)
                    self.assertEqual(getattr(self.policy.load(), field), int(value))

    def test_a_rejected_range_changes_nothing_at_all(self) -> None:
        response = self.post(manage_all_vms=True, daemon_port=80)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.policy.load().manage_all_vms, "the valid part of a refused request is not applied either")
        self.assertEqual(self.events(), [])

    def test_a_float_that_is_not_a_whole_number_is_rejected(self) -> None:
        for body in ({"daemon_port": 8080.5}, {"screenshot_max_width": 640.25}):
            with self.subTest(body=body):
                self.assertEqual(self.client.post("/api/policy", json=body).status_code, 400)


# ================================================================================================
# Per-VM agent settings
# ================================================================================================


class VmAgentEndpointTests(ApiTestCase):
    def post(self, ident: str = UBUNTU, **body: Any):
        return self.client.post(f"/api/vms/{ident}/agent", json=body)

    def test_agent_updates_change_the_policy_and_return_the_effective_settings(self) -> None:
        response = self.post(agent_control=False, auto_checkpoint=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"agent_control": False, "paused": False, "admin_exec": True, "inside_agent": False, "inside_self_manage": False,
             "auto_checkpoint": True, "confirm_destructive": False, "manage_all_vms": False, "signin_user": None, "has_password": False},
        )
        entry = self.policy.load().vm(UBUNTU)
        self.assertEqual((entry.agent_control, entry.auto_checkpoint, entry.name), (False, True, "Ubuntu Dev"))

    def test_every_documented_field_can_be_changed(self) -> None:
        for field, value in (("agent_control", False), ("paused", True), ("admin_exec", False), ("inside_agent", True),
                             ("inside_self_manage", True), ("auto_checkpoint", True), ("confirm_destructive", True)):
            with self.subTest(field=field):
                self.assertEqual(self.post(**{field: value}).status_code, 200)
                self.assertEqual(getattr(self.policy.load().vm(UBUNTU), field), value)

    def test_agent_control_can_be_set_back_to_the_default_with_null(self) -> None:
        self.post(agent_control=False)
        self.assertEqual(self.post(agent_control=None).status_code, 200)
        self.assertIsNone(self.policy.load().vm(UBUNTU).agent_control)

    def test_has_password_comes_from_the_keychain(self) -> None:
        self.secrets.has_password.return_value = True
        self.assertIs(self.post(paused=True).json()["has_password"], True)
        self.secrets.has_password.assert_awaited_with(UBUNTU)

    def test_the_effective_pause_includes_the_global_one(self) -> None:
        self.policy.update(lambda p: setattr(p, "agents_paused", True))
        self.assertIs(self.post(auto_checkpoint=False).json()["paused"], True)

    def test_turning_on_the_inside_agent_issues_a_token_but_never_returns_it(self) -> None:
        response = self.post(inside_agent=True)
        token = self.policy.load().vm(UBUNTU).token
        self.assertTrue(token and token.startswith("pmcp_"))
        self.assertNotIn(token, response.text)
        self.assertEqual(self.policy.vm_for_token(token), UBUNTU)

    def test_only_the_documented_fields_may_be_changed(self) -> None:
        for field in ("token", "signin_user", "name", "has_password", "version", "bogus"):
            with self.subTest(field=field):
                response = self.post(**{field: "x"})
                self.assertEqual(response.status_code, 400)
                self.assertIn(f"unknown VM agent fields: {field}", response.json()["error"])
        self.assertEqual(self.policy.load().vms, {}, "nothing was written")

    def test_unknown_fields_are_listed_alphabetically(self) -> None:
        self.assertIn("unknown VM agent fields: a, b, z", self.post(z=1, a=2, b=3).json()["error"])

    def test_wrongly_typed_values_are_rejected(self) -> None:
        for body in ({"agent_control": "banana"}, {"paused": 5}, {"admin_exec": []}, {"inside_agent": {}}, {"paused": None}):
            with self.subTest(body=body):
                self.assertEqual(self.post(**body).status_code, 400)
        self.assertEqual(self.policy.load().vms, {})

    def test_the_activity_log_says_what_changed_for_which_vm(self) -> None:
        self.post(agent_control=False, paused=True)
        (entry,) = self.events()
        self.assertEqual(entry["summary"], "Ubuntu Dev: agent_control=off, paused=on")
        self.assertEqual((entry["vm"], entry["vm_name"], entry["source"], entry["client"]), (UBUNTU, "Ubuntu Dev", "user", "app"))

    def test_other_vms_are_untouched(self) -> None:
        self.post(paused=True)
        self.assertFalse(self.policy.load().vm(WINDOWS).paused)

    def test_accepted_string_values_take_effect_and_are_logged_as_what_they_mean(self) -> None:
        # Fixed: {"agent_control": "off"} used to be stored raw and the log line, testing the raw string, said "=on".
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            response = self.post(agent_control="off", paused="true", admin_exec=0)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual((data["agent_control"], data["paused"], data["admin_exec"]), (False, True, False))
        entry = self.policy.load().vm(UBUNTU)
        self.assertEqual((entry.agent_control, entry.paused, entry.admin_exec), (False, True, False))
        on_disk = json.loads(self.policy.path.read_text(encoding="utf-8"))["vms"][UBUNTU]
        self.assertEqual((on_disk["agent_control"], on_disk["paused"], on_disk["admin_exec"]), (False, True, False))
        self.assertEqual(self.events()[-1]["summary"], "Ubuntu Dev: agent_control=off, paused=on, admin_exec=off")
        self.assertEqual([str(w.message) for w in caught if "serializer" in str(w.message)], [])


# ================================================================================================
# Power
# ================================================================================================


class PowerEndpointTests(ApiTestCase):
    def power(self, action: Any, ident: str = UBUNTU):
        return self.client.post(f"/api/vms/{ident}/power", json={"action": action})

    def test_each_action_calls_the_matching_lifecycle_operation(self) -> None:
        expected = {"start": "start", "stop": "stop", "kill": "kill", "suspend": "suspend", "resume": "resume", "restart": "restart", "pause": "pause"}
        for action, operation in expected.items():
            with self.subTest(action=action):
                self.lifecycle.calls.clear()
                response = self.power(action)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"ok": True, "message": f"{operation} done"})
                self.assertEqual([(name, uuid) for name, uuid, _ in self.lifecycle.calls], [(operation, UBUNTU)])

    def test_kill_is_a_forced_stop(self) -> None:
        self.power("kill")
        self.assertEqual(self.lifecycle.calls, [("kill", UBUNTU, {"force": True})])
        self.lifecycle.calls.clear()
        self.power("stop")
        self.assertEqual(self.lifecycle.calls, [("stop", UBUNTU, {"force": False})])

    def test_unknown_actions_are_refused_with_the_valid_ones_listed(self) -> None:
        for action in ("reboot", "", None, 7, "START"):
            with self.subTest(action=action):
                response = self.power(action)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], "action must be one of: start, stop, kill, suspend, resume, restart, pause")
        self.assertEqual(self.lifecycle.calls, [])

    def test_a_missing_action_is_refused(self) -> None:
        self.assertEqual(self.client.post(f"/api/vms/{UBUNTU}/power", json={}).status_code, 400)
        self.assertEqual(self.client.post(f"/api/vms/{UBUNTU}/power").status_code, 400)

    def test_successes_are_logged(self) -> None:
        self.power("start")
        (entry,) = self.events()
        self.assertEqual((entry["summary"], entry["ok"], entry["vm"], entry["vm_name"], entry["source"]), ("Start Ubuntu Dev", True, UBUNTU, "Ubuntu Dev", "user"))

    def test_failures_are_logged_and_reported(self) -> None:
        self.lifecycle.error = RuntimeError("The VM is already running")
        response = self.power("start")
        self.assertEqual((response.status_code, response.json()), (500, {"error": "The VM is already running"}))
        (entry,) = self.events()
        self.assertEqual((entry["ok"], entry["error"], entry["summary"]), (False, "The VM is already running", "start Ubuntu Dev"))

    def test_the_sdk_worker_forgets_a_vm_that_stopped_or_restarted(self) -> None:
        for action in ("stop", "kill", "restart"):
            with self.subTest(action=action):
                self.native.calls.clear()
                self.power(action)
                self.assertEqual(self.native.calls, [("forget", {"uuid": UBUNTU})])
        for action in ("start", "suspend", "resume", "pause"):
            with self.subTest(action=action):
                self.native.calls.clear()
                self.power(action)
                self.assertEqual(self.native.calls, [])

    def test_a_failure_to_forget_does_not_fail_the_request(self) -> None:
        self.native.error = RuntimeError("worker gone")
        self.assertEqual(self.power("stop").status_code, 200)

    def test_an_unknown_vm_is_a_404_and_nothing_runs(self) -> None:
        self.assertEqual(self.power("start", "Nope").status_code, 404)
        self.assertEqual(self.lifecycle.calls, [])


# ================================================================================================
# Screen
# ================================================================================================


class ScreenEndpointTests(ApiTestCase):
    def test_a_running_vm_returns_the_image_bytes_uncached(self) -> None:
        response = self.client.get(f"/api/vms/{UBUNTU}/screen")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"\xff\xd8JPEGDATA")
        self.assertEqual(response.headers["content-type"], "image/jpeg")
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_the_defaults_are_jpeg_at_960_pixels_with_moderate_quality(self) -> None:
        self.client.get(f"/api/vms/{UBUNTU}/screen")
        (call,) = self.computer.calls
        self.assertEqual((call["uuid"], call["max_size"], call["image_format"], call["quality"]), (UBUNTU, (960, 960), "jpeg", 70))

    def test_png_and_jpeg_spellings(self) -> None:
        for given, expected in (("png", "png"), ("PNG", "png"), ("jpeg", "jpeg"), ("jpg", "jpeg"), ("JPG", "jpeg"), ("gif", "png")):
            with self.subTest(format=given):
                self.computer.calls.clear()
                self.client.get(f"/api/vms/{UBUNTU}/screen", params={"format": given})
                self.assertEqual(self.computer.calls[0]["image_format"], expected)

    def test_the_mime_type_is_the_one_the_capture_reports(self) -> None:
        self.computer.shot = Shot(b"\x89PNG", "image/png", Geometry(1, 1, 1, 1), None, (1, 1), 0.0)
        self.assertEqual(self.client.get(f"/api/vms/{UBUNTU}/screen").headers["content-type"], "image/png")

    def test_max_width_is_clamped_to_a_sensible_range(self) -> None:
        for given, expected in ((100, 160), (0, 160), (-5, 160), (960, 960), (2000, 2000), (3840, 3840), (99999, 3840)):
            with self.subTest(max_width=given):
                self.computer.calls.clear()
                self.client.get(f"/api/vms/{UBUNTU}/screen", params={"max_width": given})
                self.assertEqual(self.computer.calls[0]["max_size"], (expected, expected))

    def test_a_non_numeric_width_is_a_client_error(self) -> None:
        self.assertEqual(self.client.get(f"/api/vms/{UBUNTU}/screen", params={"max_width": "wide"}).status_code, 400)
        self.assertEqual(self.computer.calls, [])

    def test_a_vm_that_is_not_running_is_a_conflict_and_is_not_captured(self) -> None:
        for state in ("stopped", "suspended", "paused", "starting"):
            with self.subTest(state=state):
                self.runner.states[WINDOWS] = state.upper()
                response = self.client.get(f"/api/vms/{WINDOWS}/screen")
                self.assertEqual((response.status_code, response.json()), (409, {"error": f"VM is {state}"}))
        self.assertEqual(self.computer.calls, [])

    def test_a_capture_failure_is_a_conflict_with_the_reason(self) -> None:
        self.computer.error = RuntimeError("The VM is not running (or is suspended/paused)")
        response = self.client.get(f"/api/vms/{UBUNTU}/screen")
        self.assertEqual((response.status_code, response.json()["error"]), (409, "The VM is not running (or is suspended/paused)"))


# ================================================================================================
# Snapshots
# ================================================================================================


class SnapshotEndpointTests(ApiTestCase):
    def test_listing_returns_every_snapshot(self) -> None:
        response = self.client.get(f"/api/vms/{UBUNTU}/snapshots")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([s["id"] for s in response.json()], ["s1", "s2"])
        self.assertEqual(response.json()[1], {"id": "s2", "name": "Before upgrade", "date": "2026-02-01 10:00:00", "state": "running", "current": True, "parent_id": "s1"})
        self.assertEqual(self.snapshots.calls, [("list", (UBUNTU,))])

    def test_creating_a_snapshot(self) -> None:
        response = self.client.post(f"/api/vms/{UBUNTU}/snapshots", json={"name": "  Checkpoint  ", "description": "before the demo"})
        self.assertEqual((response.status_code, response.json()), (200, {"ok": True, "message": "created Checkpoint", "snapshot_id": "s3"}))
        self.assertEqual(self.snapshots.calls[-1], ("create", (UBUNTU, "Checkpoint", "before the demo")))
        self.assertEqual(self.events()[0]["summary"], "Snapshot 'Checkpoint' of Ubuntu Dev")

    def test_the_description_is_optional(self) -> None:
        self.client.post(f"/api/vms/{UBUNTU}/snapshots", json={"name": "x"})
        self.assertEqual(self.snapshots.calls[-1], ("create", (UBUNTU, "x", None)))

    def test_a_snapshot_needs_a_name(self) -> None:
        for body in ({}, {"name": ""}, {"name": "   "}, {"name": None}, {"description": "only"}):
            with self.subTest(body=body):
                response = self.client.post(f"/api/vms/{UBUNTU}/snapshots", json=body)
                self.assertEqual((response.status_code, response.json()), (400, {"error": "name is required"}))
        self.assertEqual([c for c in self.snapshots.calls if c[0] == "create"], [])

    def test_deleting_a_snapshot(self) -> None:
        response = self.client.delete(f"/api/vms/{UBUNTU}/snapshots/s1")
        self.assertEqual((response.status_code, response.json()), (200, {"ok": True, "message": "deleted s1"}))
        self.assertEqual(self.snapshots.calls[-1], ("delete", (UBUNTU, "s1")))
        self.assertEqual(self.events()[0]["summary"], "Deleted snapshot s1 of Ubuntu Dev")

    def test_reverting_leaves_a_note_for_the_agent_and_makes_the_worker_forget_the_vm(self) -> None:
        response = self.client.post(f"/api/vms/{UBUNTU}/snapshots/s1/revert")
        self.assertEqual((response.status_code, response.json()), (200, {"ok": True, "message": "reverted to s1"}))
        self.assertEqual(self.snapshots.calls[-1], ("revert", (UBUNTU, "s1")))
        (note,) = notes.read_notes(UBUNTU)
        self.assertEqual((note["author"], note["kind"]), ("user", "revert"))
        self.assertIn("s1", note["text"])
        self.assertIn("Work done after it is gone", note["text"])
        self.assertEqual(self.native.calls, [("forget", {"uuid": UBUNTU})])
        self.assertEqual(self.events()[0]["summary"], "Reverted Ubuntu Dev to s1")

    def test_snapshots_may_be_addressed_by_name(self) -> None:
        self.client.post(f"/api/vms/{UBUNTU}/snapshots/Clean%20install/revert")
        self.assertEqual(self.snapshots.calls[-1], ("revert", (UBUNTU, "Clean install")))

    def test_a_failed_revert_leaves_no_note_and_reports_the_error(self) -> None:
        self.snapshots.error = RuntimeError("Snapshot 'nope' was not uniquely found")
        response = self.client.post(f"/api/vms/{UBUNTU}/snapshots/nope/revert")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(notes.read_notes(UBUNTU), [])
        self.assertEqual(self.native.calls, [])

    def test_a_forgetting_failure_does_not_fail_a_revert(self) -> None:
        self.native.error = RuntimeError("worker gone")
        self.assertEqual(self.client.post(f"/api/vms/{UBUNTU}/snapshots/s1/revert").status_code, 200)

    def test_failures_are_reported(self) -> None:
        self.snapshots.error = RuntimeError("disk full")
        for response in (self.client.post(f"/api/vms/{UBUNTU}/snapshots", json={"name": "x"}), self.client.delete(f"/api/vms/{UBUNTU}/snapshots/s1")):
            self.assertEqual((response.status_code, response.json()), (500, {"error": "disk full"}))


# ================================================================================================
# The agent inside a VM
# ================================================================================================


class InsideEndpointTests(ApiTestCase):
    URLS = ["http://10.211.55.2:7865/mcp", "http://10.37.129.2:7865/mcp"]

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch("parallels_mcp.daemon.inside_urls", return_value=list(self.URLS))
        self.inside_urls = patcher.start()
        self.addCleanup(patcher.stop)

    def get(self):
        return self.client.get(f"/api/vms/{UBUNTU}/inside")

    def test_when_off_there_is_no_token_and_no_snippets(self) -> None:
        self.assertEqual(self.get().json(), {"enabled": False, "token": None, "urls": self.URLS, "snippets": {}})

    def test_a_token_that_is_kept_while_off_is_not_exposed(self) -> None:
        self.policy.update_vm(UBUNTU, inside_agent=True)
        self.policy.update_vm(UBUNTU, inside_agent=False)
        data = self.get().json()
        self.assertEqual((data["enabled"], data["token"], data["snippets"]), (False, None, {}))

    def test_when_on_the_token_and_ready_to_paste_snippets_are_returned(self) -> None:
        token = self.policy.update_vm(UBUNTU, inside_agent=True).token
        data = self.get().json()
        self.assertEqual((data["enabled"], data["token"], data["urls"]), (True, token, self.URLS))
        snippets = data["snippets"]
        self.assertIn("claude-code", snippets)
        self.assertIn("json", snippets)
        for name, text in snippets.items():
            with self.subTest(snippet=name):
                self.assertIn(token, text)
                self.assertIn(self.URLS[0], text)
                self.assertNotIn(self.URLS[1], text, "snippets use the first address")
        self.assertIn("claude mcp add", snippets["claude-code"])
        self.assertEqual(json.loads(snippets["json"])["mcpServers"][DEFAULT_SERVER_NAME]["headers"]["Authorization"], f"Bearer {token}")

    def test_without_a_vm_network_address_there_are_no_snippets(self) -> None:
        self.inside_urls.return_value = []
        self.policy.update_vm(UBUNTU, inside_agent=True)
        data = self.get().json()
        self.assertEqual((data["enabled"], data["urls"], data["snippets"]), (True, [], {}))
        self.assertTrue(data["token"])

    def test_rotating_replaces_the_token_and_logs_it(self) -> None:
        old = self.policy.update_vm(UBUNTU, inside_agent=True).token
        response = self.client.post(f"/api/vms/{UBUNTU}/inside/rotate")
        self.assertEqual(response.status_code, 200)
        new = response.json()["token"]
        self.assertNotEqual(new, old)
        self.assertIsNone(self.policy.vm_for_token(old))
        self.assertEqual(self.policy.vm_for_token(new), UBUNTU)
        self.assertIn(new, response.json()["snippets"]["json"])
        self.assertEqual(self.events()[0]["summary"], "Rotated the inside-agent token for Ubuntu Dev")

    def test_rotating_needs_the_inside_agent_to_be_on(self) -> None:
        response = self.client.post(f"/api/vms/{UBUNTU}/inside/rotate")
        self.assertEqual((response.status_code, response.json()), (400, {"error": "Turn on 'Agent inside the VM' first."}))
        self.assertIsNone(self.policy.load().vm(UBUNTU).token)
        self.assertEqual(self.events(), [])

    def test_setting_up_an_agent_inside_the_vm(self) -> None:
        connect = mock.AsyncMock(return_value={"ok": True, "message": "Added to claude-code inside the VM.", "log": "wrote x"})
        with mock.patch("parallels_mcp.agents.connect_inside", new=connect):
            response = self.client.post(f"/api/vms/{UBUNTU}/inside/setup", json={"agent": "claude-code"})
        self.assertEqual((response.status_code, response.json()["ok"]), (200, True))
        connect.assert_awaited_once_with("claude-code", UBUNTU)
        entry = self.events()[0]
        self.assertEqual((entry["summary"], entry["ok"]), ("Set up claude-code inside Ubuntu Dev", True))

    def test_a_failed_setup_is_a_500_and_is_logged_with_the_reason(self) -> None:
        connect = mock.AsyncMock(return_value={"ok": False, "message": "Turn on 'Agent inside the VM' for this VM first."})
        with mock.patch("parallels_mcp.agents.connect_inside", new=connect):
            response = self.client.post(f"/api/vms/{UBUNTU}/inside/setup", json={"agent": "codex"})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["message"], "Turn on 'Agent inside the VM' for this VM first.")
        entry = self.events()[0]
        self.assertEqual((entry["ok"], entry["error"]), (False, "Turn on 'Agent inside the VM' for this VM first."))

    def test_a_config_that_could_not_be_read_is_a_failure_in_the_usual_shape(self) -> None:
        refusal = RuntimeError("/home/a/.claude.json in the guest is not UTF-8 text; it was left unchanged.")
        with mock.patch("parallels_mcp.agents.connect_inside", new=mock.AsyncMock(side_effect=refusal)):
            response = self.client.post(f"/api/vms/{UBUNTU}/inside/setup", json={"agent": "claude-code"})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"ok": False, "message": str(refusal), "log": ""})
        self.assertEqual(self.events()[0]["error"], str(refusal))

    def test_setup_needs_an_agent(self) -> None:
        for body in ({}, {"agent": ""}, {"agent": None}):
            with self.subTest(body=body):
                response = self.client.post(f"/api/vms/{UBUNTU}/inside/setup", json=body)
                self.assertEqual((response.status_code, response.json()), (400, {"error": "agent is required"}))


# ================================================================================================
# Passwords: the API stores and checks them but never returns one
# ================================================================================================


class PasswordEndpointTests(ApiTestCase):
    URL = f"/api/vms/{UBUNTU}/password"

    def all_output(self) -> str:
        return self.log.path.read_text(encoding="utf-8") if self.log.path.exists() else ""

    def test_with_nothing_stored(self) -> None:
        self.assertEqual(self.client.get(self.URL).json(), {"user": None, "has_password": False})

    def test_the_stored_user_is_reported_but_never_the_password(self) -> None:
        self.secrets.get_password.return_value = ("dev", PASSWORD)
        response = self.client.get(self.URL)
        self.assertEqual(response.json(), {"user": "dev", "has_password": True})
        self.assertNotIn(PASSWORD, response.text)

    def test_the_policys_remembered_user_is_shown_when_the_keychain_has_nothing(self) -> None:
        self.policy.update_vm(UBUNTU, signin_user="dev")
        self.assertEqual(self.client.get(self.URL).json(), {"user": "dev", "has_password": False})

    def test_storing_a_password(self) -> None:
        response = self.client.post(self.URL, json={"user": "  dev  ", "password": PASSWORD})
        self.assertEqual((response.status_code, response.json()), (200, {"user": "dev", "has_password": True}))
        self.secrets.set_password.assert_awaited_once_with(UBUNTU, "dev", PASSWORD)
        self.assertEqual(self.policy.load().vm(UBUNTU).signin_user, "dev")
        self.assertEqual(self.policy.load().vm(UBUNTU).name, "Ubuntu Dev")

    def test_the_password_is_not_echoed_logged_or_written_to_the_policy(self) -> None:
        response = self.client.post(self.URL, json={"user": "dev", "password": PASSWORD})
        self.assertNotIn(PASSWORD, response.text)
        self.assertNotIn(PASSWORD, self.all_output())
        self.assertNotIn(PASSWORD, self.policy.path.read_text(encoding="utf-8"))
        self.assertEqual(self.events()[0]["summary"], "Stored a sign-in password for dev on Ubuntu Dev")

    def test_passwords_are_passed_on_exactly_as_typed(self) -> None:
        for password in ('p"w\\d', "  padded  ", "café 日本", "a" * 500, "#$%^&*()", "12345"):
            with self.subTest(password=password[:12]):
                self.client.post(self.URL, json={"user": "dev", "password": password})
                self.assertEqual(self.secrets.set_password.await_args.args[2], password)

    def test_a_non_string_password_is_converted_to_text(self) -> None:
        self.client.post(self.URL, json={"user": "dev", "password": 12345})
        self.assertEqual(self.secrets.set_password.await_args.args[2], "12345")

    def test_both_a_user_and_a_password_are_required(self) -> None:
        for body in ({}, {"user": "dev"}, {"password": PASSWORD}, {"user": "", "password": "x"}, {"user": "  ", "password": "x"}, {"user": "a", "password": ""}):
            with self.subTest(body={k: ("***" if k == "password" else v) for k, v in body.items()}):
                response = self.client.post(self.URL, json=body)
                self.assertEqual((response.status_code, response.json()), (400, {"error": "user and password are required"}))
        self.secrets.set_password.assert_not_awaited()

    def test_a_keychain_error_is_reported_without_the_password(self) -> None:
        self.secrets.set_password.side_effect = control_api.secrets.KeychainError("Could not save the password to the Keychain: locked")
        response = self.client.post(self.URL, json={"user": "dev", "password": PASSWORD})
        self.assertEqual(response.status_code, 500)
        self.assertNotIn(PASSWORD, response.text)
        self.assertIsNone(self.policy.load().vm(UBUNTU).signin_user, "the policy is not updated for a password that was not saved")
        self.assertNotIn(PASSWORD, self.all_output())

    def test_a_refused_user_name_is_a_client_error(self) -> None:
        self.secrets.set_password.side_effect = ValueError("passwords and user names cannot contain line breaks")
        response = self.client.post(self.URL, json={"user": "al\nex", "password": PASSWORD})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(PASSWORD, response.text)

    def test_removing_a_password(self) -> None:
        self.policy.update_vm(UBUNTU, signin_user="dev")
        response = self.client.delete(self.URL)
        self.assertEqual((response.status_code, response.json()), (200, {"user": None, "has_password": False}))
        self.secrets.delete_password.assert_awaited_once_with(UBUNTU)
        self.assertIsNone(self.policy.load().vm(UBUNTU).signin_user)
        self.assertEqual(self.events()[0]["summary"], "Removed the sign-in password for Ubuntu Dev")

    def test_no_endpoint_response_ever_contains_the_password(self) -> None:
        self.secrets.get_password.return_value = ("dev", PASSWORD)
        responses = [
            self.client.get(self.URL),
            self.client.post(self.URL, json={"user": "dev", "password": PASSWORD}),
            self.client.post(f"/api/vms/{UBUNTU}/agent", json={"paused": False}),
            self.client.get(f"/api/vms/{UBUNTU}/inside"),
            self.client.delete(self.URL),
            self.client.get("/api/activity"),
        ]
        for response in responses:
            self.assertNotIn(PASSWORD, response.text)


# ================================================================================================
# Activity feed
# ================================================================================================


class ActivityEndpointTests(ApiTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.put_events(
            [
                event("2026-10-11T10:00:00.000Z", UBUNTU, "Ubuntu Dev", "e1"),
                event("2026-10-11T10:00:01.000Z", WINDOWS, "Windows 11", "e2"),
                event("2026-10-11T10:00:02.000Z", UBUNTU, "Ubuntu Dev", "e3"),
                event("2026-10-11T10:00:02.000Z", UBUNTU, "Ubuntu Dev", "e4"),
                event("2026-10-11T10:00:03.500Z", None, None, "e5"),
            ]
        )

    def summaries(self, **params: Any) -> list[str]:
        response = self.client.get("/api/activity", params=params)
        self.assertEqual(response.status_code, 200)
        return [e["summary"] for e in response.json()["events"]]

    def test_events_come_back_oldest_first(self) -> None:
        response = self.client.get("/api/activity")
        self.assertEqual(set(response.json()), {"events"})
        self.assertEqual(self.summaries(), ["e1", "e2", "e3", "e4", "e5"])

    def test_events_carry_the_documented_fields(self) -> None:
        (first, *_) = self.client.get("/api/activity").json()["events"]
        for key in ("ts", "session", "pid", "source", "client", "vm", "vm_name", "action", "summary", "ok"):
            self.assertIn(key, first)

    def test_an_empty_log_is_an_empty_list(self) -> None:
        self.log.path.unlink()
        self.assertEqual(self.client.get("/api/activity").json(), {"events": []})

    def test_limit_keeps_the_most_recent_events(self) -> None:
        self.assertEqual(self.summaries(limit=2), ["e4", "e5"])

    def test_limit_is_clamped(self) -> None:
        self.assertEqual(self.summaries(limit=0), ["e5"], "at least one")
        self.assertEqual(self.summaries(limit=-3), ["e5"])
        self.assertEqual(len(self.summaries(limit=999999)), 5)

    def test_the_limit_ceiling_is_two_thousand(self) -> None:
        self.put_events([event(f"2026-10-11T11:{i // 60:02d}:{i % 60:02d}.000Z", UBUNTU, "Ubuntu Dev", f"n{i}") for i in range(2100)])
        self.assertEqual(len(self.client.get("/api/activity", params={"limit": 999999}).json()["events"]), 2000)
        self.assertEqual(len(self.client.get("/api/activity").json()["events"]), 200, "the default is 200")

    def test_a_non_numeric_limit_is_a_client_error(self) -> None:
        self.assertEqual(self.client.get("/api/activity", params={"limit": "many"}).status_code, 400)

    def test_filtering_by_vm_uuid_or_name(self) -> None:
        self.assertEqual(self.summaries(vm=UBUNTU), ["e1", "e3", "e4"])
        self.assertEqual(self.summaries(vm="{" + UBUNTU.upper() + "}"), ["e1", "e3", "e4"])
        self.assertEqual(self.summaries(vm="windows 11"), ["e2"])
        self.assertEqual(self.summaries(vm="nobody"), [])

    def test_after_returns_events_from_that_timestamp_on(self) -> None:
        self.assertEqual(self.summaries(after="2026-10-11T10:00:01.000Z"), ["e2", "e3", "e4", "e5"])
        self.assertEqual(self.summaries(after="2026-10-11T10:00:01.500Z"), ["e3", "e4", "e5"])

    def test_after_is_inclusive_because_events_can_share_a_millisecond(self) -> None:
        """Polling with the last seen timestamp must not lose the sibling written in the same millisecond."""

        self.assertEqual(self.summaries(after="2026-10-11T10:00:02.000Z"), ["e3", "e4", "e5"])

    def test_after_the_last_event_there_is_only_that_event_or_nothing(self) -> None:
        self.assertEqual(self.summaries(after="2026-10-11T10:00:03.500Z"), ["e5"])
        self.assertEqual(self.summaries(after="2026-10-11T10:00:03.501Z"), [])
        self.assertEqual(self.summaries(after="2099-01-01T00:00:00.000Z"), [])

    def test_after_with_a_limit_keeps_the_newest_of_the_new_events(self) -> None:
        self.assertEqual(self.summaries(after="2026-10-11T10:00:00.000Z", limit=2), ["e4", "e5"])

    def test_after_and_vm_combine(self) -> None:
        self.assertEqual(self.summaries(after="2026-10-11T10:00:01.000Z", vm=UBUNTU), ["e3", "e4"])

    def test_after_looks_past_the_default_limit(self) -> None:
        """Without `after` the newest `limit` events are read; with it the window is large enough to find old ones."""

        self.put_events([event(f"2026-10-11T12:{i // 60:02d}:{i % 60:02d}.000Z", UBUNTU, "Ubuntu Dev", f"n{i}") for i in range(300)])
        self.assertEqual(self.summaries(after="2026-10-11T12:00:00.000Z", limit=500)[0], "n0")

    def test_events_without_a_timestamp_are_never_newer_than_a_cursor(self) -> None:
        with open(self.log.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"summary": "no ts"}) + "\n")
        self.assertNotIn("no ts", self.summaries(after="2026-10-11T10:00:00.000Z"))


# ================================================================================================
# Agents, doctor and status
# ================================================================================================


class AgentsEndpointTests(ApiTestCase):
    def test_listing_the_agents_on_this_mac(self) -> None:
        rows = [{"id": "claude-code", "name": "Claude Code", "detected": True, "configured": False, "supports_inside": True, "notes": ""}]
        with mock.patch("parallels_mcp.agents.list_host_agents", return_value=rows):
            response = self.client.get("/api/agents")
        self.assertEqual((response.status_code, response.json()), (200, rows))

    def test_connecting_and_disconnecting(self) -> None:
        connect = mock.AsyncMock(return_value={"ok": True, "message": "Added."})
        with mock.patch("parallels_mcp.agents.connect_host", new=connect):
            added = self.client.post("/api/agents/claude-code/connect", json={})
            removed = self.client.post("/api/agents/cursor/disconnect", json={})
        self.assertEqual((added.status_code, added.json()), (200, {"ok": True, "message": "Added."}))
        self.assertEqual(removed.status_code, 200)
        self.assertEqual([(c.args, c.kwargs) for c in connect.await_args_list], [(("claude-code",), {"remove": False}), (("cursor",), {"remove": True})])
        self.assertEqual([e["summary"] for e in self.events()], ["Added to claude-code", "Removed from cursor"])
        self.assertTrue(all(e["ok"] and e["source"] == "user" for e in self.events()))

    def test_a_failed_connection_is_a_500_and_is_logged(self) -> None:
        connect = mock.AsyncMock(return_value={"ok": False, "message": "claude failed"})
        with mock.patch("parallels_mcp.agents.connect_host", new=connect):
            response = self.client.post("/api/agents/claude-code/connect", json={})
        self.assertEqual((response.status_code, response.json()["message"]), (500, "claude failed"))
        entry = self.events()[0]
        self.assertEqual((entry["ok"], entry["error"]), (False, "claude failed"))


class DoctorEndpointTests(ApiTestCase):
    def test_the_host_report(self) -> None:
        report = SimpleNamespace(model_dump=lambda: {"all_ok": True, "host_checks": [], "guest_checks": []})
        doctor = mock.AsyncMock(return_value=report)
        with mock.patch("parallels_mcp.doctor.run_doctor_report", new=doctor):
            response = self.client.get("/api/doctor")
        self.assertEqual((response.status_code, response.json()), (200, {"all_ok": True, "host_checks": [], "guest_checks": []}))
        doctor.assert_awaited_once_with()

    def test_a_vm_report_uses_the_guest_service(self) -> None:
        report = SimpleNamespace(model_dump=lambda: {"all_ok": False, "host_checks": [], "guest_checks": [{"name": "x"}]})
        doctor = mock.AsyncMock(return_value=report)
        with mock.patch("parallels_mcp.doctor.run_doctor_report", new=doctor):
            response = self.client.get("/api/doctor", params={"vm": UBUNTU})
        self.assertEqual(response.json()["all_ok"], False)
        doctor.assert_awaited_once_with(guest=self.guest, vm=UBUNTU)


class StatusEndpointTests(ApiTestCase):
    def test_status_adds_the_daemon_details_and_leaves_the_shared_sdk_worker_alone(self) -> None:
        data = {"version": "1.0.0", "parallels": {"sdk": True}, "policy": {}, "vms": []}
        status_data = mock.AsyncMock(return_value=data)
        daemon_info_path().write_text(
            json.dumps({"pid": 4242, "port": 7865, "started_at": "2026-10-11T21:40:00Z", "mcp_urls": ["http://127.0.0.1:7865/mcp"],
                        "control_token": "pmcpc_secret", "host_token": "pmcph_secret"}),
            encoding="utf-8",
        )
        with mock.patch("parallels_mcp.cli.status_data", new=status_data):
            response = self.client.get("/api/status")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["daemon"],
            {"pid": 4242, "port": 7865, "started_at": "2026-10-11T21:40:00Z", "mcp_urls": ["http://127.0.0.1:7865/mcp"]},
        )
        status_data.assert_awaited_once_with(close_native=False)
        self.assertNotIn("pmcpc_secret", response.text)
        self.assertNotIn("pmcph_secret", response.text)

    def test_without_a_daemon_file_the_daemon_fields_are_null(self) -> None:
        with mock.patch("parallels_mcp.cli.status_data", new=mock.AsyncMock(return_value={"vms": []})):
            response = self.client.get("/api/status")
        self.assertEqual(response.json()["daemon"], {"pid": None, "port": None, "started_at": None, "mcp_urls": None})

    def test_failures_are_reported_as_errors(self) -> None:
        with mock.patch("parallels_mcp.cli.status_data", new=mock.AsyncMock(side_effect=RuntimeError("prlctl missing"))):
            response = self.client.get("/api/status")
        self.assertEqual((response.status_code, response.json()), (500, {"error": "prlctl missing"}))


if __name__ == "__main__":
    unittest.main()
