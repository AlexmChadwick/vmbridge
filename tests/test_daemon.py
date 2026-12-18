"""The background daemon: the ASGI guard in front of /mcp and /api, network helpers and the LaunchAgent."""

import asyncio
import atexit
import importlib.util
import ipaddress
import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-daemon-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import __version__, daemon  # noqa: E402
from parallels_mcp.daemon import Guard, _is_loopback, _json  # noqa: E402
from parallels_mcp.paths import daemon_info_path, state_dir  # noqa: E402
from parallels_mcp.policy import PolicyStore  # noqa: E402

UBUNTU = "11111111-1111-1111-1111-111111111111"
WINDOWS = "22222222-2222-2222-2222-222222222222"
CONTROL, HOST = "pmcpc_test-control-token", "pmcph_test-host-token"
LOOPBACK = ("127.0.0.1", 7865)
SHARED_NET = ("10.211.55.2", 7865)
UBUNTU_IP = "10.211.55.28"  # where each VM's requests come from
WINDOWS_IP = "10.211.55.30"


def nets(addresses: list[str]) -> list[ipaddress.IPv4Interface]:
    """The Mac's addresses on Parallels networks, as daemon.parallels_host_networks returns them."""

    return [ipaddress.IPv4Interface(f"{a}/24") for a in addresses]


class FakeAddresses:
    """Stands in for daemon.VmAddresses (which asks prlctl): a fixed address book."""

    def __init__(self, by_vm: dict[str, set[str]]) -> None:
        self.by_vm = by_vm
        self.asked: list[tuple[str, str]] = []

    async def belongs_to(self, uuid: str, address: str) -> bool:
        self.asked.append((uuid, address))
        return address in self.by_vm.get(uuid.strip("{}").lower(), set())
HAS_TESTCLIENT = bool(importlib.util.find_spec("httpx2") or importlib.util.find_spec("httpx"))


class DaemonTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="pmcp-test-daemon-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = mock.patch.dict(
            os.environ, {"PARALLELS_MCP_HOME": str(self.home / "state"), "PARALLELS_MCP_NO_ELICIT": "1"}
        )
        env.start()
        self.addCleanup(env.stop)
        env_without_port = {k: v for k, v in os.environ.items() if k != "PARALLELS_MCP_PORT"}
        clean = mock.patch.dict(os.environ, env_without_port, clear=True)
        clean.start()
        self.addCleanup(clean.stop)
        self.policy = PolicyStore()
        self.fake_home = self.home / "fakehome"
        self.fake_home.mkdir()
        home_patch = mock.patch.object(Path, "home", return_value=self.fake_home)
        home_patch.start()
        self.addCleanup(home_patch.stop)

    @property
    def plist_path(self) -> Path:
        return self.fake_home / "Library" / "LaunchAgents" / f"{daemon.LAUNCH_AGENT_LABEL}.plist"

    def write_info(self, **info: Any) -> None:
        daemon_info_path().write_text(json.dumps(info), encoding="utf-8")


# ================================================================================================
# The ASGI guard
# ================================================================================================


class RecordingApp:
    """The app behind the guard: answers 200 and remembers the scopes it was given."""

    def __init__(self) -> None:
        self.scopes: list[dict[str, Any]] = []

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        self.scopes.append(scope)
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"inner app"})


class Reply:
    def __init__(self, messages: list[dict[str, Any]]) -> None:
        start = next(m for m in messages if m["type"] == "http.response.start")
        self.status: int = start["status"]
        self.headers = {k.decode(): v.decode() for k, v in start["headers"]}
        self.raw = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")

    @property
    def json(self) -> Any:
        return json.loads(self.raw)

    @property
    def from_inner_app(self) -> bool:
        return self.raw == b"inner app"


class GuardTestCase(DaemonTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app = RecordingApp()
        self.addresses = FakeAddresses({UBUNTU: {UBUNTU_IP}, WINDOWS: {WINDOWS_IP}})
        self.guard = Guard(self.app, control_token=CONTROL, host_token=HOST, vm_addresses=self.addresses)  # type: ignore[arg-type]

    def request(self, path: str, token: str | None = None, *, server: Any = LOOPBACK, headers: list[tuple[bytes, bytes]] | None = None,
                method: str = "GET", scope_type: str = "http", authorization: str | None = None, client: str | None = None) -> Reply:
        import asyncio

        hdrs = list(headers or [])
        if authorization is not None:
            hdrs.append((b"authorization", authorization.encode("latin-1")))
        elif token is not None:
            hdrs.append((b"authorization", f"Bearer {token}".encode()))
        scope: dict[str, Any] = {"type": scope_type, "path": path, "method": method, "headers": hdrs}
        if server is not ...:
            scope["server"] = server
        # By default a request on loopback comes from the Mac, any other from the Ubuntu VM.
        scope["client"] = (client or ("127.0.0.1" if server == LOOPBACK else UBUNTU_IP), 50123)
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        asyncio.run(self.guard(scope, receive, send))
        return Reply(sent)

    def enable_inside(self, uuid: str = UBUNTU) -> str:
        return self.policy.update_vm(uuid, inside_agent=True).token


class HealthTests(GuardTestCase):
    def test_health_answers_without_any_token_on_any_interface(self) -> None:
        for server in (LOOPBACK, SHARED_NET, ("192.168.1.20", 7865), ("::1", 7865), ...):
            with self.subTest(server=server):
                reply = self.request("/health", server=server)
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.json, {"ok": True, "version": __version__})
        self.assertEqual(self.app.scopes, [], "the guard answers by itself")

    def test_health_is_json_with_a_matching_content_length(self) -> None:
        reply = self.request("/health")
        self.assertEqual(reply.headers["content-type"], "application/json")
        self.assertEqual(int(reply.headers["content-length"]), len(reply.raw))

    def test_health_reveals_nothing_but_the_version(self) -> None:
        self.assertEqual(set(self.request("/health").json), {"ok", "version"})

    def test_health_ignores_a_wrong_token(self) -> None:
        self.assertEqual(self.request("/health", "garbage").status, 200)

    def test_non_http_scopes_do_not_skip_the_guard(self) -> None:
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {"type": "websocket.connect"}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        for path in ("/api/status", "/api", "/mcp", "/mcp/", "/MCP"):
            sent.clear()
            websocket = {
                "type": "websocket",
                "path": path,
                "headers": [(b"authorization", f"Bearer {CONTROL}".encode())],
                "server": LOOPBACK,
                "client": ("127.0.0.1", 9),
            }
            asyncio.run(self.guard(websocket, receive, send))
            self.assertEqual(self.app.scopes, [], path)
            self.assertTrue(
                any(message.get("type") == "websocket.close" and message.get("code") == 1008 for message in sent),
                path,
            )

        sent.clear()
        asyncio.run(self.guard({"type": "http.request", "path": "/mcp", "headers": [], "server": LOOPBACK}, receive, send))
        self.assertEqual(self.app.scopes, [])
        self.assertFalse(any(message.get("type") == "websocket.close" for message in sent))

        async def startup() -> dict[str, Any]:
            return {"type": "lifespan.startup"}

        lifespan = {"type": "lifespan", "path": "/mcp"}
        asyncio.run(self.guard(lifespan, startup, send))
        self.assertEqual([scope["type"] for scope in self.app.scopes], ["lifespan"])

    def test_only_the_exact_path_is_health(self) -> None:
        for path in ("/health/x", "/healthz", "/Health", "/health/"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path).status, 404)


class ApiAccessTests(GuardTestCase):
    def test_the_control_token_on_loopback_reaches_the_app(self) -> None:
        reply = self.request("/api/status", CONTROL)
        self.assertEqual(reply.status, 200)
        self.assertTrue(reply.from_inner_app)
        self.assertEqual(self.app.scopes[0]["path"], "/api/status")

    def test_every_api_path_is_guarded(self) -> None:
        for path in ("/api", "/api/status", "/api/vms/abc/power", "/api/activity"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path).status, 401)
                self.assertTrue(self.request(path, CONTROL).from_inner_app)

    def test_only_loopback_may_use_the_api_even_with_the_right_token(self) -> None:
        for server in (SHARED_NET, ("192.168.1.20", 7865), ("0.0.0.0", 7865), ("10.37.129.2", 7865)):
            with self.subTest(server=server):
                reply = self.request("/api/status", CONTROL, server=server)
                self.assertEqual(reply.status, 403)
                self.assertIn("127.0.0.1", reply.json["error"])
        self.assertEqual(self.app.scopes, [])

    def test_the_address_check_comes_before_the_token_check(self) -> None:
        self.assertEqual(self.request("/api/status", None, server=SHARED_NET).status, 403)
        self.assertEqual(self.request("/api/status", "wrong", server=SHARED_NET).status, 403)

    def test_loopback_spellings(self) -> None:
        for server in (("127.0.0.1", 1), ("127.0.0.2", 1), ("::1", 1)):
            with self.subTest(server=server):
                self.assertTrue(self.request("/api/status", CONTROL, server=server).from_inner_app)

    def test_an_unknown_server_address_is_not_loopback(self) -> None:
        for server in (..., None, ("", 0), ("/tmp/daemon.sock", None), ("localhost", 7865), ("not an ip", 1)):
            with self.subTest(server=server):
                self.assertEqual(self.request("/api/status", CONTROL, server=server).status, 403)

    def test_a_missing_or_wrong_control_token_is_unauthorised(self) -> None:
        for token in (None, "", "wrong", CONTROL + "x", CONTROL[:-1], CONTROL.upper()):
            with self.subTest(token=token):
                reply = self.request("/api/status", token)
                self.assertEqual(reply.status, 401)
                self.assertIn("control token", reply.json["error"])
        self.assertEqual(self.app.scopes, [])

    def test_other_tokens_do_not_open_the_api(self) -> None:
        vm_token = self.enable_inside()
        for token in (HOST, vm_token):
            with self.subTest(token=token[:8]):
                self.assertEqual(self.request("/api/status", token).status, 401)

    def test_the_authorization_scheme_must_be_bearer(self) -> None:
        for value in (f"Basic {CONTROL}", CONTROL, f"Token {CONTROL}", "Bearer", "Bearer "):
            with self.subTest(value=value):
                self.assertEqual(self.request("/api/status", authorization=value).status, 401)

    def test_the_scheme_case_and_surrounding_spaces_do_not_matter(self) -> None:
        for value in (f"bearer {CONTROL}", f"BEARER {CONTROL}", f"Bearer   {CONTROL}  "):
            with self.subTest(value=value):
                self.assertTrue(self.request("/api/status", authorization=value).from_inner_app)

    def test_header_names_are_matched_without_regard_to_case(self) -> None:
        reply = self.request("/api/status", headers=[(b"Authorization", f"Bearer {CONTROL}".encode())])
        self.assertTrue(reply.from_inner_app)

    def test_a_header_with_non_ascii_bytes_is_just_a_wrong_token(self) -> None:
        # BUG (parallels_mcp/daemon.py:144 and :150): the header is decoded as latin-1 and handed to secrets.compare_digest(),
        # which raises TypeError ("comparing strings with non-ASCII characters is not supported") for such a token. Anyone who
        # can reach the port - on /mcp that includes every VM on the Shared network - can make the guard crash with a 500
        # instead of answering 401. PolicyStore.vm_for_token() has the same problem. Compare as bytes instead.
        for path in ("/api/status", "/mcp"):
            for value in (b"Bearer \xff\xfe\x00", "Bearer caf\u00e9".encode("latin-1")):
                with self.subTest(path=path, value=value):
                    reply = self.request(path, headers=[(b"authorization", value)], server=SHARED_NET if path == "/mcp" else LOOPBACK)
                    self.assertEqual(reply.status, 401)

    def test_the_last_authorization_header_counts(self) -> None:
        reply = self.request("/api/status", headers=[(b"authorization", b"Bearer wrong"), (b"authorization", f"Bearer {CONTROL}".encode())])
        self.assertTrue(reply.from_inner_app)

    def test_the_request_is_passed_on_unchanged(self) -> None:
        self.request("/api/vms/abc/power", CONTROL, method="POST")
        scope = self.app.scopes[0]
        self.assertEqual((scope["path"], scope["method"]), ("/api/vms/abc/power", "POST"))


class McpAccessTests(GuardTestCase):
    def test_no_token_is_refused_with_a_bearer_challenge(self) -> None:
        reply = self.request("/mcp")
        self.assertEqual(reply.status, 401)
        self.assertEqual(reply.headers["www-authenticate"], 'Bearer realm="vmbridge"')
        self.assertIn("Authorization: Bearer", reply.json["error"])
        self.assertIn("agent token", reply.json["error"])
        self.assertEqual(self.app.scopes, [])

    def test_every_refusal_carries_the_challenge_header(self) -> None:
        for token in (None, "", "garbage", CONTROL):
            with self.subTest(token=token):
                reply = self.request("/mcp", token)
                self.assertEqual((reply.status, reply.headers.get("www-authenticate")), (401, 'Bearer realm="vmbridge"'))

    def test_the_host_token_works_on_loopback(self) -> None:
        self.assertTrue(self.request("/mcp", HOST).from_inner_app)

    def test_the_host_token_is_refused_from_the_vm_network(self) -> None:
        for server in (SHARED_NET, ("10.37.129.2", 7865), ("192.168.0.9", 7865)):
            with self.subTest(server=server):
                self.assertEqual(self.request("/mcp", HOST, server=server).status, 401)
        self.assertEqual(self.app.scopes, [])

    def test_a_vm_token_works_from_any_interface(self) -> None:
        token = self.enable_inside()
        for server in (LOOPBACK, SHARED_NET, ("10.37.129.2", 7865), ("::1", 7865), ...):
            with self.subTest(server=server):
                self.assertTrue(self.request("/mcp", token, server=server).from_inner_app)

    def test_each_vms_token_is_accepted(self) -> None:
        token_a, token_b = self.enable_inside(UBUNTU), self.enable_inside(WINDOWS)
        self.assertTrue(self.request("/mcp", token_a, server=SHARED_NET, client=UBUNTU_IP).from_inner_app)
        self.assertTrue(self.request("/mcp", token_b, server=SHARED_NET, client=WINDOWS_IP).from_inner_app)

    def test_a_vm_token_is_refused_from_another_vms_address(self) -> None:
        # A clone of the Ubuntu VM carries its token inside the guest, but has its own address.
        token = self.enable_inside(UBUNTU)
        for client in (WINDOWS_IP, "10.211.55.99"):
            with self.subTest(client=client):
                reply = self.request("/mcp", token, server=SHARED_NET, client=client)
                self.assertEqual(reply.status, 403)
                self.assertIn("belongs to a different VM", reply.json["error"])
                self.assertIn("clone", reply.json["error"])
        self.assertEqual(self.app.scopes, [])
        self.assertIn((UBUNTU, "10.211.55.99"), self.addresses.asked)

    def test_a_vm_token_works_from_the_mac_itself(self) -> None:
        token = self.enable_inside(UBUNTU)
        self.assertTrue(self.request("/mcp", token, server=LOOPBACK).from_inner_app)
        self.assertEqual(self.addresses.asked, [], "loopback needs no address check")

    def test_a_vm_token_stops_working_when_the_vm_is_switched_off(self) -> None:
        token = self.enable_inside()
        self.policy.update_vm(UBUNTU, inside_agent=False)
        self.assertEqual(self.request("/mcp", token, server=SHARED_NET).status, 401)

    def test_a_rotated_token_replaces_the_old_one_immediately(self) -> None:
        old = self.enable_inside()
        new = self.policy.rotate_token(UBUNTU)
        self.assertEqual(self.request("/mcp", old, server=SHARED_NET).status, 401)
        self.assertTrue(self.request("/mcp", new, server=SHARED_NET).from_inner_app)

    def test_the_control_token_does_not_open_mcp(self) -> None:
        self.assertEqual(self.request("/mcp", CONTROL).status, 401)

    def test_garbage_and_near_miss_tokens_are_refused(self) -> None:
        vm_token = self.enable_inside()
        for token in ("garbage", HOST + "x", HOST[:-1], vm_token + "x", vm_token[:-1], vm_token.upper(), "pmcp_"):
            with self.subTest(token=token[:12]):
                self.assertEqual(self.request("/mcp", token, server=SHARED_NET).status, 401)

    def test_every_mcp_path_is_guarded(self) -> None:
        for path in ("/mcp", "/mcp/", "/mcp/messages"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path).status, 401)
                self.assertTrue(self.request(path, HOST).from_inner_app)

    def test_without_a_server_address_the_host_token_is_refused_but_a_vm_token_is_not(self) -> None:
        vm_token = self.enable_inside()
        self.assertEqual(self.request("/mcp", HOST, server=...).status, 401)
        self.assertTrue(self.request("/mcp", vm_token, server=...).from_inner_app)

    def test_the_scheme_must_be_bearer(self) -> None:
        self.assertEqual(self.request("/mcp", authorization=f"Basic {HOST}").status, 401)
        self.assertTrue(self.request("/mcp", authorization=f"bearer {HOST}").from_inner_app)


class OtherPathTests(GuardTestCase):
    def test_unknown_paths_are_not_found_whoever_asks(self) -> None:
        for path in ("/", "/metrics", "/MCP", "/Api/status", "//mcp", "/favicon.ico", "/health/../api/status", ""):
            for token in (None, HOST, CONTROL):
                with self.subTest(path=path, token=token):
                    reply = self.request(path, token)
                    self.assertEqual(reply.status, 404)
                    self.assertEqual(reply.json, {"error": "not found"})
        self.assertEqual(self.app.scopes, [])

    def test_lifespan_and_other_non_http_scopes_pass_straight_through(self) -> None:
        import asyncio

        for scope_type in ("lifespan",):
            with self.subTest(scope_type=scope_type):
                asyncio.run(self.guard({"type": scope_type}, mock.AsyncMock(), mock.AsyncMock()))
        self.assertEqual([s["type"] for s in self.app.scopes], ["lifespan"], "the MCP app needs its lifespan events")

    def test_a_scope_without_a_path_is_not_found(self) -> None:
        import asyncio

        sent: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        asyncio.run(self.guard({"type": "http", "headers": []}, mock.AsyncMock(), send))
        self.assertEqual(Reply(sent).status, 404)


class JsonHelperTests(unittest.IsolatedAsyncioTestCase):
    async def test_json_writes_a_complete_response(self) -> None:
        sent: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await _json(send, 418, {"error": "teapot ☕"}, extra_headers=[(b"x-extra", b"1")])
        reply = Reply(sent)
        self.assertEqual(reply.status, 418)
        self.assertEqual(reply.json, {"error": "teapot ☕"})
        self.assertEqual(reply.headers["x-extra"], "1")
        self.assertEqual(int(reply.headers["content-length"]), len(reply.raw))
        self.assertEqual([m["type"] for m in sent], ["http.response.start", "http.response.body"])


# ================================================================================================
# The real app through Starlette's test client
# ================================================================================================


@unittest.skipUnless(HAS_TESTCLIENT, "starlette's TestClient needs httpx2 (or httpx), which is not installed")
class BuiltAppTests(DaemonTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import logging

        cls._quieted = {name: logging.getLogger(name).level for name in ("httpx", "httpx2", "httpcore", "httpcore2")}
        for name in cls._quieted:
            logging.getLogger(name).setLevel(logging.WARNING)

    @classmethod
    def tearDownClass(cls) -> None:
        import logging

        for name, level in cls._quieted.items():
            logging.getLogger(name).setLevel(level)

    def client(self, host: str = "127.0.0.1"):
        from starlette.testclient import TestClient

        app = daemon.build_app(control_token=CONTROL, host_token=HOST, hosts=["127.0.0.1", "10.211.55.2"], port=7865)
        return TestClient(app, base_url=f"http://{host}:7865", raise_server_exceptions=False)

    def test_build_app_returns_the_guard_around_the_mcp_and_control_routes(self) -> None:
        app = daemon.build_app(control_token=CONTROL, host_token=HOST, hosts=["127.0.0.1"], port=7865)
        self.assertIsInstance(app, Guard)
        self.assertEqual((app.control_token, app.host_token), (CONTROL, HOST))
        paths = {getattr(route, "path", None) for route in app.app.router.routes}
        self.assertIn("/mcp", paths)
        for expected in ("/api/status", "/api/policy", "/api/vms/{uuid}/agent", "/api/vms/{uuid}/power", "/api/activity", "/api/doctor"):
            self.assertIn(expected, paths)

    def test_health_works_through_the_whole_stack(self) -> None:
        response = self.client().get("/health")
        self.assertEqual((response.status_code, response.json()), (200, {"ok": True, "version": __version__}))

    def test_the_api_needs_the_control_token_and_loopback(self) -> None:
        client = self.client()
        self.assertEqual(client.get("/api/nothing-here").status_code, 401)
        self.assertEqual(client.get("/api/nothing-here", headers={"Authorization": f"Bearer {HOST}"}).status_code, 401)
        self.assertEqual(client.get("/api/nothing-here", headers={"Authorization": f"Bearer {CONTROL}"}).status_code, 404, "authorised: the app itself answers")
        remote = self.client("10.211.55.2")
        self.assertEqual(remote.get("/api/nothing-here", headers={"Authorization": f"Bearer {CONTROL}"}).status_code, 403)

    def test_mcp_without_a_token_is_challenged(self) -> None:
        response = self.client("10.211.55.2").post("/mcp", json={})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["www-authenticate"], 'Bearer realm="vmbridge"')

    def test_a_wrong_method_on_a_control_route_is_rejected_by_the_app_not_the_guard(self) -> None:
        response = self.client().get("/api/policy", headers={"Authorization": f"Bearer {CONTROL}"})
        self.assertEqual(response.status_code, 405)


# ================================================================================================
# Network helpers
# ================================================================================================


class LoopbackTests(unittest.TestCase):
    def test_loopback_addresses(self) -> None:
        for address in ("127.0.0.1", "127.0.0.2", "127.255.255.254", "::1"):
            with self.subTest(address=address):
                self.assertTrue(_is_loopback(address))

    def test_everything_else_is_not(self) -> None:
        for address in ("10.211.55.2", "192.168.1.1", "0.0.0.0", "::", "fe80::1", "8.8.8.8", "128.0.0.1", "", None, "localhost", "not-an-ip", "127.0.0", "1.2.3.4.5"):
            with self.subTest(address=address):
                self.assertFalse(_is_loopback(address))


class HostAddressTests(unittest.TestCase):
    def setUp(self) -> None:
        daemon._NETWORK_CACHE = None  # every test asks prlsrvctl afresh
        self.addCleanup(setattr, daemon, "_NETWORK_CACHE", None)

    def test_answers_are_reused_for_a_short_while(self) -> None:
        shared = json.dumps({"Parallels adapter": {"IPv4 address": "10.211.55.2"}})
        calls: list[list[str]] = []

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            calls.append(argv)
            return self.completed(shared if argv[3] == "Shared" else "{}")

        with mock.patch("parallels_mcp.daemon.subprocess.run", side_effect=run):
            self.assertEqual(daemon.parallels_host_addresses(), ["10.211.55.2"])
            self.assertEqual(daemon.parallels_host_addresses(), ["10.211.55.2"])
            self.assertEqual(len(calls), 2, "one prlsrvctl call per network, not per request")
            daemon.parallels_host_addresses(max_age=0)
            self.assertEqual(len(calls), 4, "the daemon asks afresh when it binds")

    def completed(self, stdout: str) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")

    def addresses(self, *outputs: Any) -> list[str]:
        answers = list(outputs)

        def fake_run(argv: list[str], **kwargs: Any) -> Any:
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch("parallels_mcp.daemon.subprocess.run", side_effect=fake_run) as run:
            result = daemon.parallels_host_addresses(max_age=0)
        self.run_calls = run.call_args_list
        return result

    def info(self, ip: str | None) -> subprocess.CompletedProcess:
        return self.completed(json.dumps({"Parallels adapter": {"IPv4 address": ip}} if ip else {"Parallels adapter": {}}))

    def test_the_shared_and_host_only_addresses_are_returned_in_that_order(self) -> None:
        self.assertEqual(self.addresses(self.info("10.211.55.2"), self.info("10.37.129.2")), ["10.211.55.2", "10.37.129.2"])

    def test_each_network_is_asked_about_through_prlsrvctl_without_a_shell(self) -> None:
        self.addresses(self.info("10.211.55.2"), self.info("10.37.129.2"))
        argvs = [call.args[0] for call in self.run_calls]
        self.assertEqual(argvs, [["prlsrvctl", "net", "info", "Shared", "-j"], ["prlsrvctl", "net", "info", "Host-Only", "-j"]])
        for call in self.run_calls:
            self.assertEqual(call.kwargs, {"capture_output": True, "text": True, "timeout": 10})

    def test_a_network_without_an_adapter_address_is_skipped(self) -> None:
        self.assertEqual(self.addresses(self.info(None), self.info("10.37.129.2")), ["10.37.129.2"])
        self.assertEqual(self.addresses(self.completed(""), self.completed("{}")), [])
        self.assertEqual(self.addresses(self.completed('{"Parallels adapter": null}'), self.info("10.0.0.1")), ["10.0.0.1"])

    def test_values_that_are_not_ipv4_addresses_are_skipped(self) -> None:
        for bad in ("not an ip", "10.211.55", "300.1.1.1", "fe80::1", "10.211.55.2/24"):
            with self.subTest(value=bad):
                self.assertEqual(self.addresses(self.info(bad), self.info("10.37.129.2")), ["10.37.129.2"])

    def test_a_missing_or_failing_prlsrvctl_gives_no_addresses(self) -> None:
        self.assertEqual(self.addresses(FileNotFoundError("prlsrvctl"), FileNotFoundError("prlsrvctl")), [])
        self.assertEqual(self.addresses(subprocess.TimeoutExpired("prlsrvctl", 10), self.info("10.37.129.2")), ["10.37.129.2"])
        self.assertEqual(self.addresses(PermissionError("no"), subprocess.SubprocessError("boom")), [])

    def test_unparsable_output_is_skipped(self) -> None:
        self.assertEqual(self.addresses(self.completed("not json at all"), self.info("10.37.129.2")), ["10.37.129.2"])


class PortAndUrlTests(DaemonTestCase):
    def test_the_port_defaults_to_7865(self) -> None:
        self.assertEqual(daemon.configured_port(), 7865)

    def test_the_policy_file_can_change_it(self) -> None:
        self.policy.update(lambda p: setattr(p, "daemon_port", 9000))
        self.assertEqual(daemon.configured_port(), 9000)

    def test_the_environment_beats_the_policy_file(self) -> None:
        self.policy.update(lambda p: setattr(p, "daemon_port", 9000))
        with mock.patch.dict(os.environ, {"PARALLELS_MCP_PORT": "8123"}):
            self.assertEqual(daemon.configured_port(), 8123)
        with mock.patch.dict(os.environ, {"PARALLELS_MCP_PORT": ""}):
            self.assertEqual(daemon.configured_port(), 9000, "an empty value is no value")

    def test_a_zero_port_in_the_policy_falls_back_to_the_default(self) -> None:
        self.policy.update(lambda p: setattr(p, "daemon_port", 0))
        self.assertEqual(daemon.configured_port(), 7865)

    def test_inside_urls_use_each_vm_network_address(self) -> None:
        with mock.patch("parallels_mcp.daemon.parallels_host_networks", return_value=nets(["10.211.55.2", "10.37.129.2"])):
            self.assertEqual(daemon.inside_urls(), ["http://10.211.55.2:7865/mcp", "http://10.37.129.2:7865/mcp"])

    def test_an_explicit_port_is_used(self) -> None:
        with mock.patch("parallels_mcp.daemon.parallels_host_networks", return_value=nets(["10.211.55.2"])):
            self.assertEqual(daemon.inside_urls(9999), ["http://10.211.55.2:9999/mcp"])

    def test_the_configured_port_is_the_default(self) -> None:
        self.policy.update(lambda p: setattr(p, "daemon_port", 9000))
        with mock.patch("parallels_mcp.daemon.parallels_host_networks", return_value=nets(["10.211.55.2"])):
            self.assertEqual(daemon.inside_urls(), ["http://10.211.55.2:9000/mcp"])

    def test_a_running_daemons_own_port_wins_over_the_configured_one(self) -> None:
        self.policy.update(lambda p: setattr(p, "daemon_port", 9000))
        self.write_info(pid=os.getpid(), port=7999)  # started with --port 7999
        with mock.patch("parallels_mcp.daemon.parallels_host_networks", return_value=nets(["10.211.55.2"])):
            self.assertEqual(daemon.inside_urls(), ["http://10.211.55.2:7999/mcp"])

    def test_a_stale_daemon_file_does_not_decide_the_port(self) -> None:
        self.policy.update(lambda p: setattr(p, "daemon_port", 9000))
        self.write_info(pid=424242, port=7999)
        with mock.patch("parallels_mcp.daemon.parallels_host_networks", return_value=nets(["10.211.55.2"])), \
                mock.patch("parallels_mcp.daemon.os.kill", side_effect=ProcessLookupError):
            self.assertEqual(daemon.inside_urls(), ["http://10.211.55.2:9000/mcp"])

    def test_a_vm_gets_only_the_urls_of_the_networks_it_is_on(self) -> None:
        both = nets(["10.211.55.2", "10.37.129.2"])
        with mock.patch("parallels_mcp.daemon.parallels_host_networks", return_value=both):
            self.assertEqual(daemon.inside_urls(7865, ["10.211.55.28", "fdb2::1"]), ["http://10.211.55.2:7865/mcp"])
            self.assertEqual(daemon.inside_urls(7865, ["10.37.129.5"]), ["http://10.37.129.2:7865/mcp"])
            self.assertEqual(len(daemon.inside_urls(7865, ["10.211.55.28", "10.37.129.5"])), 2)
            # Not on a Parallels network (bridged), or addresses unknown: offer every URL.
            self.assertEqual(len(daemon.inside_urls(7865, ["192.168.1.40"])), 2)
            self.assertEqual(len(daemon.inside_urls(7865, [])), 2)
            self.assertEqual(len(daemon.inside_urls(7865, ["garbage"])), 2)

    def test_no_vm_network_means_no_urls(self) -> None:
        with mock.patch("parallels_mcp.daemon.parallels_host_networks", return_value=nets([])):
            self.assertEqual(daemon.inside_urls(), [])


# ================================================================================================
# daemon.json and status
# ================================================================================================


class InfoAndStatusTests(DaemonTestCase):
    def test_read_info_of_a_missing_or_broken_file_is_none(self) -> None:
        self.assertIsNone(daemon.read_info())
        daemon_info_path().write_text("{broken", encoding="utf-8")
        self.assertIsNone(daemon.read_info())

    def test_read_info_returns_what_the_daemon_wrote(self) -> None:
        self.write_info(pid=123, port=7865)
        self.assertEqual(daemon.read_info(), {"pid": 123, "port": 7865})

    def test_pid_alive(self) -> None:
        self.assertTrue(daemon._pid_alive(os.getpid()))
        for pid in (None, 0, "", "abc", "12x"):
            with self.subTest(pid=pid):
                self.assertFalse(daemon._pid_alive(pid))  # type: ignore[arg-type]

    def test_a_pid_that_no_longer_exists_is_not_alive(self) -> None:
        with mock.patch("parallels_mcp.daemon.os.kill", side_effect=ProcessLookupError):
            self.assertFalse(daemon._pid_alive(424242))

    def test_pid_alive_only_probes_with_signal_zero(self) -> None:
        ps = subprocess.CompletedProcess([], 0, stdout="/Users/me/.local/bin/parallels-pro-mcp daemon run\n", stderr="")
        with mock.patch("parallels_mcp.daemon.os.kill") as kill, mock.patch("parallels_mcp.daemon.subprocess.run", return_value=ps):
            self.assertTrue(daemon._pid_alive("4242"))
        kill.assert_called_once_with(4242, 0)

    def test_a_recycled_pid_is_not_the_daemon(self) -> None:
        ps = subprocess.CompletedProcess([], 0, stdout="/Applications/Safari.app/Contents/MacOS/Safari\n", stderr="")
        with mock.patch("parallels_mcp.daemon.os.kill"), mock.patch("parallels_mcp.daemon.subprocess.run", return_value=ps):
            self.assertFalse(daemon._pid_alive(4242))
        python = subprocess.CompletedProcess([], 0, stdout="/usr/bin/python3 -m parallels_mcp daemon run\n", stderr="")
        with mock.patch("parallels_mcp.daemon.os.kill"), mock.patch("parallels_mcp.daemon.subprocess.run", return_value=python):
            self.assertTrue(daemon._pid_alive(4242))

    def test_status_without_a_daemon(self) -> None:
        status = daemon.daemon_status()
        self.assertEqual(
            status,
            {"running": False, "pid": None, "port": None, "mcp_urls": [], "started_at": None, "launch_agent_installed": False,
             "log": str(state_dir() / "daemon.log")},
        )

    def test_status_of_a_running_daemon(self) -> None:
        self.write_info(pid=os.getpid(), port=7865, started_at="2026-10-11T21:40:00Z", mcp_urls=["http://127.0.0.1:7865/mcp"])
        status = daemon.daemon_status()
        self.assertEqual((status["running"], status["pid"], status["port"]), (True, os.getpid(), 7865))
        self.assertEqual((status["started_at"], status["mcp_urls"]), ("2026-10-11T21:40:00Z", ["http://127.0.0.1:7865/mcp"]))

    def test_a_stale_daemon_file_is_not_reported_as_running(self) -> None:
        self.write_info(pid=424242, port=7865, started_at="2026-10-11T21:40:00Z", mcp_urls=["http://127.0.0.1:7865/mcp"])
        with mock.patch("parallels_mcp.daemon.os.kill", side_effect=ProcessLookupError):
            status = daemon.daemon_status()
        self.assertEqual((status["running"], status["pid"], status["started_at"], status["mcp_urls"]), (False, None, None, []))
        self.assertEqual(status["port"], 7865, "the configured port is still useful")

    def test_the_launch_agent_is_reported_when_installed(self) -> None:
        self.plist_path.parent.mkdir(parents=True)
        self.plist_path.write_bytes(plistlib.dumps({"Label": daemon.LAUNCH_AGENT_LABEL}))
        self.assertTrue(daemon.daemon_status()["launch_agent_installed"])

    def test_the_log_lives_in_the_state_directory(self) -> None:
        self.assertEqual(daemon.daemon_status()["log"], str(self.home / "state" / "daemon.log"))


# ================================================================================================
# How to launch the CLI
# ================================================================================================


class CliCommandTests(DaemonTestCase):
    def record_install(self, cli: str | None) -> None:
        (state_dir() / "install.json").write_text(json.dumps({"cli": cli, "repo": "/some/checkout"}), encoding="utf-8")

    def test_the_path_recorded_by_the_installer_comes_first(self) -> None:
        cli = self.home / "bin" / "parallels-pro-mcp"
        cli.parent.mkdir()
        cli.write_text("#!/bin/sh\n", encoding="utf-8")
        self.record_install(str(cli))
        with mock.patch("parallels_mcp.daemon.shutil.which", return_value="/usr/local/bin/parallels-pro-mcp"):
            self.assertEqual(daemon.cli_command(), [str(cli)])

    def test_a_recorded_path_that_no_longer_exists_falls_back_to_the_path_lookup(self) -> None:
        self.record_install(str(self.home / "gone"))
        with mock.patch("parallels_mcp.daemon.shutil.which", return_value="/usr/local/bin/parallels-pro-mcp") as which:
            self.assertEqual(daemon.cli_command(), ["/usr/local/bin/parallels-pro-mcp"])
        which.assert_called_once_with("vmbridge")

    def test_without_an_install_record_the_path_lookup_is_used(self) -> None:
        with mock.patch("parallels_mcp.daemon.shutil.which", return_value="/opt/homebrew/bin/parallels-pro-mcp"):
            self.assertEqual(daemon.cli_command(), ["/opt/homebrew/bin/parallels-pro-mcp"])

    def test_the_last_resort_is_this_python_running_the_package(self) -> None:
        with mock.patch("parallels_mcp.daemon.shutil.which", return_value=None):
            self.assertEqual(daemon.cli_command(), [sys.executable, "-B", "-m", "parallels_mcp"])

    def test_the_bundled_interpreter_does_not_import_a_checkout(self) -> None:
        bundled = "/Applications/VMBridge.app/Contents/Resources/python/bin/python3"
        with mock.patch("parallels_mcp.daemon.shutil.which", return_value=None), mock.patch(
            "parallels_mcp.launch.sys.executable", bundled
        ):
            self.assertEqual(daemon.cli_command(), [bundled, "-B", "-P", "-m", "parallels_mcp"])

    def test_an_empty_or_null_cli_in_the_record_is_ignored(self) -> None:
        for cli in (None, "", "   "):
            with self.subTest(cli=cli):
                self.record_install(cli)
                with mock.patch("parallels_mcp.daemon.shutil.which", return_value=None):
                    self.assertEqual(daemon.cli_command(), [sys.executable, "-B", "-m", "parallels_mcp"])

    def test_a_broken_install_record_is_ignored(self) -> None:
        for content in ("{broken", "", "\x00\x01"):
            with self.subTest(content=content):
                (state_dir() / "install.json").write_text(content, encoding="utf-8")
                with mock.patch("parallels_mcp.daemon.shutil.which", return_value=None):
                    self.assertEqual(daemon.cli_command(), [sys.executable, "-B", "-m", "parallels_mcp"])

    def test_an_install_record_that_is_valid_json_but_not_an_object_is_ignored(self) -> None:
        # BUG (parallels_mcp/daemon.py:267): only OSError and ValueError are caught, so an install.json holding a JSON array
        # or null raises AttributeError ('list' object has no attribute 'get') out of cli_command() - and with it out of
        # `daemon install` and the native app's launch. The same pattern is in gate._host_token() and read_info().
        for content in ("[]", "null", '"text"', "42"):
            (state_dir() / "install.json").write_text(content, encoding="utf-8")
            with mock.patch("parallels_mcp.daemon.shutil.which", return_value=None):
                self.assertEqual(daemon.cli_command(), [sys.executable, "-B", "-m", "parallels_mcp"])


# ================================================================================================
# LaunchAgent management (launchctl and signals are always faked)
# ================================================================================================


class LaunchAgentTests(DaemonTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.runs: list[list[str]] = []
        self.returncodes: dict[str, int] = {}
        self.stderr: dict[str, str] = {}

        def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            self.runs.append(argv)
            action = argv[1] if len(argv) > 1 else ""
            return subprocess.CompletedProcess(argv, self.returncodes.get(action, 0), stdout="", stderr=self.stderr.get(action, ""))

        patcher = mock.patch("parallels_mcp.daemon.subprocess.run", side_effect=fake_run)
        self.run_mock = patcher.start()
        self.addCleanup(patcher.stop)
        which = mock.patch("parallels_mcp.daemon.shutil.which", return_value="/usr/local/bin/parallels-pro-mcp")
        which.start()
        self.addCleanup(which.stop)
        self.domain = f"gui/{os.getuid()}"
        self.target = f"{self.domain}/{daemon.LAUNCH_AGENT_LABEL}"

    def test_installing_writes_the_plist_and_loads_it(self) -> None:
        result = daemon.install_launch_agent()
        self.assertEqual(
            result,
            {"ok": True, "plist": str(self.plist_path), "label": daemon.LAUNCH_AGENT_LABEL, "log": str(state_dir() / "daemon.log")},
        )
        plist = plistlib.loads(self.plist_path.read_bytes())
        self.assertEqual(plist["Label"], daemon.LAUNCH_AGENT_LABEL)
        self.assertEqual(plist["ProgramArguments"], ["/usr/local/bin/parallels-pro-mcp", "daemon", "run"])
        self.assertIs(plist["RunAtLoad"], True)
        self.assertEqual(plist["KeepAlive"], {"SuccessfulExit": False}, "restart after a crash, but not after a clean stop")
        self.assertEqual(plist["ThrottleInterval"], 10)
        self.assertEqual((plist["StandardOutPath"], plist["StandardErrorPath"]), (str(state_dir() / "daemon.log"),) * 2)
        self.assertIn("/opt/homebrew/bin", plist["EnvironmentVariables"]["PATH"])
        self.assertEqual(plist["EnvironmentVariables"]["PYTHONSAFEPATH"], "1")
        self.assertEqual(plist["ProcessType"], "Background")

    def test_the_old_job_is_unloaded_before_the_new_one_is_bootstrapped(self) -> None:
        daemon.install_launch_agent()
        legacy = f"{self.domain}/{daemon.LEGACY_LAUNCH_AGENT_LABEL}"
        self.assertEqual(
            self.runs,
            [
                ["launchctl", "bootout", self.target],
                ["launchctl", "bootout", legacy],
                ["launchctl", "bootstrap", self.domain, str(self.plist_path)],
            ],
        )

    def test_the_launch_agents_folder_is_created_in_the_users_home_only(self) -> None:
        self.assertFalse(self.plist_path.parent.exists())
        daemon.install_launch_agent()
        self.assertTrue(self.plist_path.parent.is_dir())
        self.assertTrue(str(self.plist_path).startswith(str(self.fake_home)))

    def test_the_cli_recorded_by_the_installer_is_what_launchd_runs(self) -> None:
        cli = self.home / "pp-cli"
        cli.write_text("#!/bin/sh\n", encoding="utf-8")
        (state_dir() / "install.json").write_text(json.dumps({"cli": str(cli)}), encoding="utf-8")
        daemon.install_launch_agent()
        self.assertEqual(plistlib.loads(self.plist_path.read_bytes())["ProgramArguments"], [str(cli), "daemon", "run"])

    def test_a_failed_bootstrap_is_reported_with_launchds_message(self) -> None:
        self.returncodes["bootstrap"] = 5
        self.stderr["bootstrap"] = "Bootstrap failed: 5: Input/output error\n"
        result = daemon.install_launch_agent()
        self.assertEqual(result, {"ok": False, "error": "Bootstrap failed: 5: Input/output error", "plist": str(self.plist_path)})

    def test_installing_twice_replaces_the_job(self) -> None:
        daemon.install_launch_agent()
        self.runs.clear()
        self.assertTrue(daemon.install_launch_agent()["ok"])
        self.assertEqual(
            [argv[1] for argv in self.runs],
            ["bootout", "bootout", "bootout", "bootstrap"],
            "the existing job is stopped, then the current and previous labels are unloaded",
        )

    def test_uninstalling_unloads_and_removes_the_plist(self) -> None:
        daemon.install_launch_agent()
        self.runs.clear()
        self.assertEqual(daemon.uninstall_launch_agent(), {"ok": True, "removed": True})
        legacy = f"{self.domain}/{daemon.LEGACY_LAUNCH_AGENT_LABEL}"
        self.assertEqual(self.runs, [["launchctl", "bootout", self.target], ["launchctl", "bootout", legacy]])
        self.assertFalse(self.plist_path.exists())

    def test_uninstalling_when_nothing_is_installed_is_harmless(self) -> None:
        self.assertEqual(daemon.uninstall_launch_agent(), {"ok": True, "removed": False})

    def test_no_real_launchctl_is_ever_run_here(self) -> None:
        daemon.install_launch_agent()
        daemon.uninstall_launch_agent()
        daemon.stop_daemon()
        self.assertTrue(self.run_mock.called)
        self.assertTrue(all(call.args[0][0] == "launchctl" for call in self.run_mock.call_args_list))


class StopDaemonTests(DaemonTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.runs: list[list[str]] = []
        def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess:
            if argv[:1] == ["ps"]:  # the "is it still our daemon?" check
                return subprocess.CompletedProcess(argv, 0, stdout="/Users/me/.local/bin/parallels-pro-mcp daemon run\n", stderr="")
            self.runs.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        patcher = mock.patch("parallels_mcp.daemon.subprocess.run", side_effect=run)
        patcher.start()
        self.addCleanup(patcher.stop)
        kill = mock.patch("parallels_mcp.daemon.os.kill")
        self.kill = kill.start()
        self.addCleanup(kill.stop)

    def test_a_running_daemon_gets_sigterm(self) -> None:
        self.write_info(pid=4242)
        self.assertEqual(daemon.stop_daemon(), {"ok": True, "stopped": 4242})
        self.assertEqual([c.args for c in self.kill.call_args_list], [(4242, 0), (4242, signal.SIGTERM)])

    def test_nothing_is_signalled_when_the_daemon_is_gone(self) -> None:
        self.write_info(pid=4242)
        self.kill.side_effect = ProcessLookupError
        self.assertEqual(daemon.stop_daemon(), {"ok": True, "stopped": None, "note": "the daemon was not running"})
        self.assertEqual([c.args for c in self.kill.call_args_list], [(4242, 0)], "only the liveness probe")

    def test_without_a_daemon_file_there_is_nothing_to_stop(self) -> None:
        self.assertEqual(daemon.stop_daemon(), {"ok": True, "stopped": None, "note": "the daemon was not running"})
        self.assertEqual(daemon.stop_daemon(quiet=True), {"ok": True, "stopped": None})
        self.kill.assert_not_called()

    def test_the_launch_agent_is_unloaded_first_when_it_exists(self) -> None:
        self.plist_path.parent.mkdir(parents=True)
        self.plist_path.write_bytes(plistlib.dumps({"Label": daemon.LAUNCH_AGENT_LABEL}))
        self.write_info(pid=4242)
        daemon.stop_daemon()
        self.assertEqual(self.runs, [["launchctl", "bootout", f"gui/{os.getuid()}/{daemon.LAUNCH_AGENT_LABEL}"]])

    def test_launchctl_is_not_touched_without_a_launch_agent(self) -> None:
        daemon.stop_daemon()
        self.assertEqual(self.runs, [])

    def test_a_negative_pid_in_the_daemon_file_never_signals_a_process_group(self) -> None:
        # BUG (parallels_mcp/daemon.py:88-95 and :318-319): the pid from daemon.json is used unvalidated. -1 passes the
        # liveness probe (kill(-1, 0) succeeds) and stop_daemon() then calls os.kill(-1, SIGTERM), which signals every
        # process the user owns; other negative values signal whole process groups. A pid must be a positive integer.
        for pid in (-1, -2, -9999):
            self.kill.reset_mock()
            self.write_info(pid=pid)
            daemon.stop_daemon()
            self.assertEqual([c for c in self.kill.call_args_list if c.args[0] < 0], [], f"signalled pid {pid}")

    def test_a_negative_pid_is_not_reported_as_a_live_daemon(self) -> None:
        # BUG (parallels_mcp/daemon.py:88): see above - kill(-1, 0) succeeds, so a corrupt daemon.json says "running".
        self.assertFalse(daemon._pid_alive(-1))


class ServeSafetyTests(unittest.TestCase):
    def test_serve_refuses_to_start_a_second_daemon(self) -> None:
        """Only the guard clause is exercised: no socket is ever opened."""

        import asyncio

        home = Path(tempfile.mkdtemp(prefix="pmcp-test-serve-"))
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        with mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": str(home)}):
            daemon_info_path().write_text(json.dumps({"pid": 4242}), encoding="utf-8")
            ps = subprocess.CompletedProcess([], 0, stdout="/usr/bin/python3 -m parallels_mcp daemon run\n", stderr="")
            with mock.patch("parallels_mcp.daemon.os.kill"), mock.patch("parallels_mcp.daemon.logging.basicConfig"), \
                    mock.patch("parallels_mcp.daemon.subprocess.run", return_value=ps), \
                    mock.patch("parallels_mcp.daemon.socket") as sockets:  # only the daemon module's name: asyncio keeps its own
                with self.assertRaises(SystemExit) as caught:
                    asyncio.run(daemon.serve(port=7865))
        self.assertIn("already running (pid 4242)", str(caught.exception))
        sockets.socket.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class VmAddressesTests(unittest.IsolatedAsyncioTestCase):
    ROWS = [
        {"uuid": "{11111111-1111-1111-1111-111111111111}", "ip": "10.211.55.28  fdb2::1 fe80::1   "},
        {"uuid": "22222222-2222-2222-2222-222222222222", "ip": "   "},
    ]

    async def test_addresses_are_matched_per_vm(self) -> None:
        book = daemon.VmAddresses()
        with mock.patch("parallels_mcp.prl.run_prlctl_json", mock.AsyncMock(return_value=self.ROWS)) as listing:
            self.assertTrue(await book.belongs_to(UBUNTU, "10.211.55.28"))
            self.assertTrue(await book.belongs_to("{" + UBUNTU.upper() + "}", "fdb2::1"))
            self.assertFalse(await book.belongs_to(WINDOWS, "10.211.55.28"), "a stopped VM has no addresses")
        listing.assert_awaited_with("list", "-a", "-f", "-o", "uuid,ip", "-j", timeout=15.0)

    async def test_an_unknown_address_triggers_one_fresh_look_but_not_a_flood(self) -> None:
        book = daemon.VmAddresses()
        with mock.patch("parallels_mcp.prl.run_prlctl_json", mock.AsyncMock(return_value=self.ROWS)) as listing:
            await book.belongs_to(UBUNTU, "10.211.55.28")
            self.assertEqual(listing.await_count, 1)
            self.assertFalse(await book.belongs_to(UBUNTU, "10.211.55.99"))
            self.assertEqual(listing.await_count, 1, "asked again at most every 2 seconds")
            book._at -= 3
            self.assertFalse(await book.belongs_to(UBUNTU, "10.211.55.99"))
            self.assertEqual(listing.await_count, 2, "a lease may just have changed: look again")

    async def test_a_failed_listing_refuses_rather_than_trusting(self) -> None:
        book = daemon.VmAddresses()
        with mock.patch("parallels_mcp.prl.run_prlctl_json", mock.AsyncMock(side_effect=RuntimeError("prlctl gone"))):
            self.assertFalse(await book.belongs_to(UBUNTU, "10.211.55.28"))
