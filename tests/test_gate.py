"""The gate every MCP tool goes through: who is calling, may they, what happened, and the screenshot reply."""

import asyncio
import atexit
import base64
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-gate-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from mcp_types import ImageContent, TextContent  # noqa: E402

from parallels_mcp import gate  # noqa: E402
from parallels_mcp.audit import SESSION_ID, ActivityLog  # noqa: E402
from parallels_mcp.computer import CaptureRateError, Geometry, Shot  # noqa: E402
from parallels_mcp.gate import (  # noqa: E402
    AUTO_CHECKPOINT_DESCRIPTION,
    MAX_PNG_BYTES,
    MUTATING,
    Consent,
    Gate,
    Target,
    _bearer,
    _client_name,
    _host_token,
    capture_for_model,
    heartbeat,
    image_block,
    session_id,
)
from parallels_mcp.paths import daemon_info_path  # noqa: E402
from parallels_mcp.policy import AgentControlError, PolicyStore, Scope  # noqa: E402
from parallels_mcp.snapshots import Snapshot  # noqa: E402
from parallels_mcp.vm import AmbiguousVmError, VmNotFoundError, VmService  # noqa: E402

UBUNTU = "11111111-1111-1111-1111-111111111111"
WINDOWS = "22222222-2222-2222-2222-222222222222"
ROWS = [
    {"uuid": "{" + UBUNTU + "}", "name": "Ubuntu Dev", "status": "running"},
    {"uuid": "{" + WINDOWS + "}", "name": "Windows 11", "status": "stopped"},
]
HOST_TOKEN = "pmcph_test-host-token"


# ------------------------------------------------------------------------------------------------ fakes


class FakeVmRunner:
    def __init__(self, rows: list[dict[str, Any]], fail_after: int | None = None) -> None:
        self.rows, self.fail_after, self.calls = rows, fail_after, 0

    async def __call__(self, *args: str, timeout: float) -> Any:
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise RuntimeError("prlctl went away")
        if args == ("list", "-a", "-j"):
            return self.rows
        raise AssertionError(f"unexpected prlctl call {args}")


class FakeSnapshots:
    """Records auto-checkpoint traffic; ``existing`` is what ``list`` returns."""

    def __init__(self) -> None:
        self.created: list[tuple[str, str, str | None]] = []
        self.deleted: list[tuple[str, str]] = []
        self.existing: list[Snapshot] = []
        self.create_error: Exception | None = None
        self.delete_error: Exception | None = None

    async def create(self, uuid: str, name: str, description: str | None = None) -> Any:
        if self.create_error:
            raise self.create_error
        self.created.append((uuid, name, description))
        return SimpleNamespace(snapshot_id="new")

    async def list(self, uuid: str) -> list[Snapshot]:
        return list(self.existing)

    async def delete(self, uuid: str, snapshot: str, delete_children: bool = False) -> Any:
        if self.delete_error:
            raise self.delete_error
        self.deleted.append((uuid, snapshot))


def shot(data: bytes = b"\x89PNG-small", mime: str = "image/png") -> Shot:
    return Shot(data=data, mime_type=mime, geometry=Geometry(2560, 1600, 1280, 800), region=None, image_size=(1280, 800), captured_at=0.0)


class FakeComputer:
    """Records the calls reply() makes; screenshots come from ``shots`` (or raise ``screenshot_error``)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.shots: list[Shot] = [shot()]
        self.screenshot_error: Exception | None = None
        self.settle_error: Exception | None = None
        self.grids: list[tuple[str, Geometry]] = []

    async def wait_until_settled(self, uuid: str, **kwargs: Any) -> bool:
        self.calls.append(("settle", (uuid,), kwargs))
        if self.settle_error:
            raise self.settle_error
        return True

    async def wait_for_complete_frame(self, uuid: str, **kwargs: Any) -> float:
        self.calls.append(("frame", (uuid,), kwargs))
        return 0.0

    async def screenshot(self, uuid: str, **kwargs: Any) -> Shot:
        self.calls.append(("screenshot", (uuid,), kwargs))
        if self.screenshot_error:
            raise self.screenshot_error
        return self.shots.pop(0) if len(self.shots) > 1 else self.shots[0]

    def remember_grid(self, uuid: str, geometry: Geometry) -> None:
        self.grids.append((uuid, geometry))

    def note_capture(self, uuid: str, *, now: float | None = None) -> None:
        self.calls.append(("note_capture", (uuid,), {}))

    async def steady_screenshot(self, uuid: str, **kwargs: Any) -> Shot:
        # The real one repeats the capture until two agree (tested in test_computer); one is enough here.
        return await self.screenshot(uuid, **kwargs)

    @property
    def names(self) -> list[str]:
        return [name for name, _, _ in self.calls]

    def shots_taken(self) -> list[dict[str, Any]]:
        return [kwargs for name, _, kwargs in self.calls if name == "screenshot"]


class HeadersRaise:
    """A context whose transport has no headers at all: touching them raises."""

    session = SimpleNamespace(client_params=SimpleNamespace(client_info=SimpleNamespace(name="stdio-agent")))

    @property
    def headers(self) -> Any:
        raise RuntimeError("no request on stdio")


def make_ctx(headers: Any = None, client: str | None = "claude-code", capabilities: Any = "unset") -> SimpleNamespace:
    info = SimpleNamespace(name=client) if client is not None else None
    params = SimpleNamespace(client_info=info)
    ctx = SimpleNamespace(headers=headers, session=SimpleNamespace(client_params=params))
    if capabilities != "unset":
        ctx.client_capabilities = capabilities
    return ctx


def bearer(token: str, client: str | None = "claude-code") -> SimpleNamespace:
    return make_ctx({"authorization": f"Bearer {token}"}, client)


def elicitation(form: bool = True, url: bool = False) -> SimpleNamespace:
    return SimpleNamespace(elicitation=SimpleNamespace(form=SimpleNamespace() if form else None, url=SimpleNamespace() if url else None))


def consent(decision: str | None) -> SimpleNamespace:
    return SimpleNamespace(action="accept", data=SimpleNamespace(decision=decision))


class GateTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="pmcp-test-gate-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": str(self.home), "PARALLELS_MCP_NO_ELICIT": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.policy = PolicyStore(self.home / "config.json")
        self.log = ActivityLog(self.home / "activity.jsonl")
        self.runner = FakeVmRunner(ROWS)
        self.snapshots = FakeSnapshots()
        self.computer = FakeComputer()
        self.gate = self.make_gate()

    def make_gate(self, **kwargs: Any) -> Gate:
        options: dict[str, Any] = dict(
            vms=VmService(self.runner), policy=self.policy, log=self.log, computer=self.computer, snapshots=self.snapshots
        )
        options.update(kwargs)
        return Gate(**options)

    def write_host_token(self, token: str | None = HOST_TOKEN) -> None:
        daemon_info_path().write_text(json.dumps({"host_token": token, "control_token": "pmcpc_x", "pid": 1}), encoding="utf-8")

    def events(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.log.read(**kwargs)

    def enable_inside(self, uuid: str = UBUNTU, **changes: Any) -> str:
        return self.policy.update_vm(uuid, inside_agent=True, **changes).token


# ================================================================================================
# Helpers
# ================================================================================================


class ClientNameTests(unittest.TestCase):
    def test_the_client_name_comes_from_the_initialize_handshake(self) -> None:
        self.assertEqual(_client_name(make_ctx(client="claude-code")), "claude-code")
        self.assertEqual(_client_name(make_ctx(client="Cursor")), "Cursor")

    def test_missing_pieces_give_none(self) -> None:
        self.assertIsNone(_client_name(make_ctx(client=None)))
        self.assertIsNone(_client_name(make_ctx(client="")))
        self.assertIsNone(_client_name(SimpleNamespace()))
        self.assertIsNone(_client_name(SimpleNamespace(session=SimpleNamespace(client_params=None))))
        self.assertIsNone(_client_name(None))

    def test_the_name_is_always_a_string(self) -> None:
        self.assertEqual(_client_name(make_ctx(client=123)), "123")  # type: ignore[arg-type]


class BearerTests(unittest.TestCase):
    def test_the_token_is_taken_from_the_authorization_header(self) -> None:
        for headers in ({"authorization": "Bearer abc"}, {"Authorization": "Bearer abc"}):
            with self.subTest(headers=headers):
                self.assertEqual(_bearer(make_ctx(headers)), "abc")

    def test_scheme_case_and_spacing_do_not_matter(self) -> None:
        for value in ("bearer abc", "BEARER abc", "Bearer   abc  ", "Bearer abc\t"):
            with self.subTest(value=value):
                self.assertEqual(_bearer(make_ctx({"authorization": value})), "abc")

    def test_anything_else_is_no_token(self) -> None:
        for headers in (None, {}, {"authorization": ""}, {"authorization": "Basic YWJj"}, {"authorization": "abc"}, {"x-other": "Bearer abc"}):
            with self.subTest(headers=headers):
                self.assertIsNone(_bearer(make_ctx(headers)))

    def test_a_context_without_headers_is_no_token(self) -> None:
        self.assertIsNone(_bearer(HeadersRaise()))
        self.assertIsNone(_bearer(SimpleNamespace()))


class HostTokenTests(GateTestCase):
    def test_the_host_token_comes_from_the_daemon_file(self) -> None:
        self.write_host_token("pmcph_abc")
        self.assertEqual(_host_token(), "pmcph_abc")

    def test_no_daemon_file_or_a_broken_one_means_no_host_token(self) -> None:
        self.assertIsNone(_host_token())
        daemon_info_path().write_text("{not json", encoding="utf-8")
        self.assertIsNone(_host_token())
        daemon_info_path().write_text('{"pid": 1}', encoding="utf-8")
        self.assertIsNone(_host_token())

    def test_a_daemon_file_that_is_valid_json_but_not_an_object_means_no_host_token(self) -> None:
        # BUG (parallels_mcp/gate.py:65): only OSError and ValueError are caught, so a daemon.json holding a JSON array or
        # null raises AttributeError ('list' object has no attribute 'get') out of Gate.scope() for every HTTP caller.
        # The same pattern is in daemon.cli_command() (install.json) and daemon.read_info() (daemon.json).
        for content in ("[]", "null", '"text"', "42"):
            daemon_info_path().write_text(content, encoding="utf-8")
            self.assertIsNone(_host_token())


# ================================================================================================
# Gate.scope
# ================================================================================================


class ScopeTests(GateTestCase):
    def test_stdio_has_no_headers_and_is_an_agent_on_the_mac(self) -> None:
        scope = self.gate.scope(make_ctx(headers=None, client="claude-code"))
        self.assertEqual((scope.kind, scope.vm_uuid, scope.client), ("mac", None, "claude-code"))
        self.assertEqual(scope.label, "mac")

    def test_a_transport_that_cannot_say_is_treated_as_stdio(self) -> None:
        scope = self.gate.scope(HeadersRaise())
        self.assertEqual((scope.kind, scope.client), ("mac", "stdio-agent"))

    def test_a_vm_token_makes_an_inside_scope_for_that_vm(self) -> None:
        token = self.enable_inside(UBUNTU)
        scope = self.gate.scope(bearer(token, "codex"))
        self.assertEqual((scope.kind, scope.vm_uuid, scope.client), ("inside", UBUNTU, "codex"))
        self.assertEqual(scope.label, f"inside:{UBUNTU}")

    def test_each_vms_token_maps_to_its_own_vm(self) -> None:
        token_a, token_b = self.enable_inside(UBUNTU), self.enable_inside(WINDOWS)
        self.assertEqual(self.gate.scope(bearer(token_a)).vm_uuid, UBUNTU)
        self.assertEqual(self.gate.scope(bearer(token_b)).vm_uuid, WINDOWS)

    def test_the_host_token_is_an_agent_on_the_mac(self) -> None:
        self.write_host_token()
        scope = self.gate.scope(bearer(HOST_TOKEN))
        self.assertEqual((scope.kind, scope.vm_uuid), ("mac", None))

    def test_a_garbage_token_is_refused(self) -> None:
        self.write_host_token()
        self.enable_inside(UBUNTU)
        for token in ("pmcp_nope", "garbage", HOST_TOKEN + "x", HOST_TOKEN[:-1], "pmcph_"):
            with self.subTest(token=token):
                with self.assertRaisesRegex(AgentControlError, "valid bearer token"):
                    self.gate.scope(bearer(token))

    def test_http_without_a_token_is_refused(self) -> None:
        self.write_host_token()
        for headers in ({}, {"x-other": "1"}, {"authorization": "Basic abc"}, {"authorization": "Bearer "}):
            with self.subTest(headers=headers):
                with self.assertRaises(AgentControlError):
                    self.gate.scope(make_ctx(headers))

    def test_the_host_token_is_refused_when_the_daemon_is_not_running(self) -> None:
        with self.assertRaises(AgentControlError):
            self.gate.scope(bearer(HOST_TOKEN))

    def test_a_vm_token_stops_working_when_inside_agent_is_switched_off(self) -> None:
        token = self.enable_inside(UBUNTU)
        self.policy.update_vm(UBUNTU, inside_agent=False)
        with self.assertRaises(AgentControlError):
            self.gate.scope(bearer(token))

    def test_a_rotated_token_replaces_the_old_one(self) -> None:
        old = self.enable_inside(UBUNTU)
        new = self.policy.rotate_token(UBUNTU)
        with self.assertRaises(AgentControlError):
            self.gate.scope(bearer(old))
        self.assertEqual(self.gate.scope(bearer(new)).vm_uuid, UBUNTU)

    def test_a_null_host_token_in_the_daemon_file_never_matches(self) -> None:
        self.write_host_token(None)
        with self.assertRaises(AgentControlError):
            self.gate.scope(bearer("None"))
        with self.assertRaises(AgentControlError):
            self.gate.scope(bearer(""))


# ================================================================================================
# Gate.target
# ================================================================================================


class TargetTests(GateTestCase):
    async def test_a_vm_is_resolved_by_name_or_uuid_and_policy_allows_it(self) -> None:
        for given in ("Ubuntu Dev", UBUNTU, "{" + UBUNTU.upper() + "}"):
            with self.subTest(vm=given):
                target = await self.gate.target(make_ctx(), given, "screen")
                self.assertEqual((target.uuid, target.name), (UBUNTU, "Ubuntu Dev"))
                self.assertEqual((target.scope.kind, target.client), ("mac", "claude-code"))

    async def test_the_target_is_a_frozen_value(self) -> None:
        target = await self.gate.target(make_ctx(), "Ubuntu Dev", "screen")
        self.assertIsInstance(target, Target)
        with self.assertRaises(AttributeError):
            target.uuid = "x"  # type: ignore[misc]

    async def test_without_a_vm_the_default_vm_is_used(self) -> None:
        gate_with_default = self.make_gate(default_vm="Windows 11")
        target = await gate_with_default.target(make_ctx(), None, "screen")
        self.assertEqual(target.uuid, WINDOWS)
        explicit = await gate_with_default.target(make_ctx(), "Ubuntu Dev", "screen")
        self.assertEqual(explicit.uuid, UBUNTU, "an explicit VM wins over the default")

    async def test_without_a_vm_and_without_a_default_the_agent_is_asked_which(self) -> None:
        with self.assertRaisesRegex(ValueError, "Which VM"):
            await self.gate.target(make_ctx(), None, "screen")
        with self.assertRaisesRegex(ValueError, "Which VM"):
            await self.gate.target(make_ctx(), "", "screen")

    async def test_an_agent_inside_a_vm_defaults_to_its_own_vm(self) -> None:
        token = self.enable_inside(UBUNTU)
        target = await self.make_gate(default_vm="Windows 11").target(bearer(token), None, "screen")
        self.assertEqual((target.uuid, target.scope.kind), (UBUNTU, "inside"))
        self.assertEqual(target.scope.label, f"inside:{UBUNTU}")

    async def test_an_agent_inside_a_vm_cannot_name_another_vm(self) -> None:
        token = self.enable_inside(UBUNTU)
        self.policy.update_vm(WINDOWS, inside_agent=True)
        with self.assertRaisesRegex(AgentControlError, "only act on its own VM"):
            await self.gate.target(bearer(token), "Windows 11", "screen")

    async def test_an_agent_inside_a_vm_may_name_its_own_vm(self) -> None:
        token = self.enable_inside(UBUNTU)
        target = await self.gate.target(bearer(token), "Ubuntu Dev", "exec")
        self.assertEqual(target.uuid, UBUNTU)

    async def test_unknown_and_ambiguous_vms_surface_the_lookup_error(self) -> None:
        with self.assertRaises(VmNotFoundError):
            await self.gate.target(make_ctx(), "Nope", "screen")
        twins = [{**ROWS[0]}, {**ROWS[1], "name": "Ubuntu Dev"}]
        with self.assertRaises(AmbiguousVmError):
            await self.make_gate(vms=VmService(FakeVmRunner(twins))).target(make_ctx(), "Ubuntu Dev", "screen")

    async def test_policy_refusals_are_raised_and_name_the_vm(self) -> None:
        self.policy.update_vm(UBUNTU, agent_control=False)
        with self.assertRaises(AgentControlError) as caught:
            await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertIn("'Ubuntu Dev'", str(caught.exception))
        await self.gate.target(make_ctx(), "Windows 11", "exec")  # other VMs are unaffected

    async def test_a_paused_vm_and_global_pause_refuse_everything_but_the_user(self) -> None:
        self.policy.update_vm(UBUNTU, paused=True)
        with self.assertRaises(AgentControlError):
            await self.gate.target(make_ctx(), "Ubuntu Dev", "screen")
        self.policy.update_vm(UBUNTU, paused=False)
        self.policy.update(lambda p: setattr(p, "agents_paused", True))
        with self.assertRaises(AgentControlError):
            await self.gate.target(make_ctx(), "Ubuntu Dev", "screen")

    async def test_a_bad_token_never_reaches_the_vm_lookup(self) -> None:
        with self.assertRaises(AgentControlError):
            await self.gate.target(bearer("garbage"), "Ubuntu Dev", "screen")
        self.assertEqual(self.runner.calls, 0)

    async def test_the_name_falls_back_to_what_the_caller_typed_when_the_list_fails(self) -> None:
        flaky = self.make_gate(vms=VmService(FakeVmRunner(ROWS, fail_after=1)))
        target = await flaky.target(make_ctx(), UBUNTU, "screen")
        self.assertEqual((target.uuid, target.name), (UBUNTU, UBUNTU))

    async def test_manage_needs_the_global_switch(self) -> None:
        with self.assertRaisesRegex(AgentControlError, "manage all VMs"):
            await self.gate.target(make_ctx(), "Ubuntu Dev", "manage")
        self.policy.update(lambda p: setattr(p, "manage_all_vms", True))
        target = await self.gate.target(make_ctx(), "Ubuntu Dev", "manage")
        self.assertEqual(target.uuid, UBUNTU)


class ConsentTests(GateTestCase):
    async def test_a_one_off_approval_lets_a_manage_call_through_without_changing_the_policy(self) -> None:
        target = await self.gate.target(make_ctx(), "Ubuntu Dev", "manage", consent=consent("allow_once"))
        self.assertEqual(target.uuid, UBUNTU)
        self.assertFalse(self.policy.load().manage_all_vms)
        (event,) = self.events()
        self.assertEqual((event["source"], event["action"], event["ok"]), ("user", "permission", True))
        self.assertIn("this once", event["summary"])
        self.assertEqual((event["vm"], event["vm_name"], event["client"]), (UBUNTU, "Ubuntu Dev", "claude-code"))

    async def test_allow_always_switches_manage_all_vms_on_for_good(self) -> None:
        await self.gate.target(make_ctx(), "Ubuntu Dev", "manage", consent=consent("allow_always"))
        self.assertTrue(self.policy.load().manage_all_vms)
        self.assertIn("always", self.events()[0]["summary"])
        await self.gate.target(make_ctx(), "Windows 11", "manage")  # no prompt needed any more

    async def test_deny_and_unknown_answers_keep_the_refusal(self) -> None:
        for decision in ("deny", None, "maybe", ""):
            with self.subTest(decision=decision):
                with self.assertRaises(AgentControlError):
                    await self.gate.target(make_ctx(), "Ubuntu Dev", "manage", consent=consent(decision))
        self.assertFalse(self.policy.load().manage_all_vms)
        self.assertEqual(self.events(), [])

    async def test_a_prompt_that_was_not_answered_keeps_the_refusal(self) -> None:
        for answer in (None, SimpleNamespace(action="decline", data=None), SimpleNamespace(action="cancel")):
            with self.subTest(answer=answer):
                with self.assertRaises(AgentControlError):
                    await self.gate.target(make_ctx(), "Ubuntu Dev", "manage", consent=answer)

    async def test_approval_only_ever_applies_to_managing_vms(self) -> None:
        self.policy.update_vm(UBUNTU, agent_control=False)
        with self.assertRaises(AgentControlError):
            await self.gate.target(make_ctx(), "Ubuntu Dev", "exec", consent=consent("allow_always"))
        self.assertIs(self.policy.load().vm(UBUNTU).agent_control, False)

    async def test_approval_never_lifts_a_pause(self) -> None:
        self.policy.update(lambda p: setattr(p, "agents_paused", True))
        with self.assertRaises(AgentControlError):
            await self.gate.target(make_ctx(), "Ubuntu Dev", "manage", consent=consent("allow_always"))
        self.assertFalse(self.policy.load().manage_all_vms)

    async def test_approval_never_overrides_a_vm_with_agent_control_off(self) -> None:
        self.policy.update_vm(UBUNTU, agent_control=False)
        for decision in ("allow_once", "allow_always"):
            with self.subTest(decision=decision):
                with self.assertRaisesRegex(AgentControlError, "Agent control is turned off"):
                    await self.gate.target(make_ctx(), "Ubuntu Dev", "manage", consent=consent(decision))
        self.assertIs(self.policy.load().vm(UBUNTU).agent_control, False)

    async def test_approval_never_lifts_a_per_vm_pause(self) -> None:
        self.policy.update_vm(UBUNTU, paused=True)
        with self.assertRaisesRegex(AgentControlError, "taken back control"):
            await self.gate.target(make_ctx(), "Ubuntu Dev", "manage", consent=consent("allow_once"))

    async def test_agents_inside_a_vm_cannot_be_approved_into_managing(self) -> None:
        token = self.enable_inside(UBUNTU)
        with self.assertRaises(AgentControlError):
            await self.gate.target(bearer(token), "Ubuntu Dev", "manage", consent=consent("allow_always"))
        self.assertFalse(self.policy.load().manage_all_vms)

    async def test_the_consent_form_offers_exactly_three_decisions(self) -> None:
        self.assertEqual(Consent(decision="allow_once").decision, "allow_once")
        with self.assertRaises(ValueError):
            Consent(decision="always")  # type: ignore[arg-type]
        options = Consent.model_json_schema()["properties"]["decision"]["enum"]
        self.assertEqual(sorted(options), ["allow_always", "allow_once", "deny"])


class ManageQuestionTests(GateTestCase):
    def setUp(self) -> None:
        super().setUp()
        env = {k: v for k, v in os.environ.items() if k != "PARALLELS_MCP_NO_ELICIT"}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, ctx: Any) -> str | None:
        return self.gate.manage_question(ctx)

    def test_a_client_that_can_show_a_form_is_asked(self) -> None:
        question = self.ask(make_ctx(capabilities=elicitation(form=True)))
        self.assertIn("manage", question)
        self.assertIn("Allow agents on this Mac to manage all VMs?", question)

    def test_a_client_that_declared_elicitation_without_details_can_show_forms(self) -> None:
        self.assertIsNotNone(self.ask(make_ctx(capabilities=SimpleNamespace(elicitation=SimpleNamespace(form=None, url=None)))))

    async def test_a_question_about_one_vm_names_it(self) -> None:
        question = await self.gate.manage_vm_question(make_ctx(capabilities=elicitation(form=True)), "Ubuntu Dev")
        self.assertIn("'Ubuntu Dev'", question)

    async def test_nobody_is_asked_about_a_vm_that_is_off_limits_anyway(self) -> None:
        ctx = make_ctx(capabilities=elicitation(form=True))
        self.policy.update_vm(UBUNTU, agent_control=False)
        self.assertIsNone(await self.gate.manage_vm_question(ctx, "Ubuntu Dev"))
        self.policy.update_vm(UBUNTU, agent_control=True, paused=True)
        self.assertIsNone(await self.gate.manage_vm_question(ctx, "Ubuntu Dev"))

    async def test_an_unknown_vm_gets_no_question(self) -> None:
        self.assertIsNone(await self.gate.manage_vm_question(make_ctx(capabilities=elicitation(form=True)), "No Such VM"))

    def test_url_only_clients_are_not_asked(self) -> None:
        self.assertIsNone(self.ask(make_ctx(capabilities=elicitation(form=False, url=True))))

    def test_clients_that_support_both_are_asked(self) -> None:
        self.assertIsNotNone(self.ask(make_ctx(capabilities=elicitation(form=True, url=True))))

    def test_clients_without_elicitation_are_not_asked(self) -> None:
        for capabilities in (None, SimpleNamespace(), SimpleNamespace(elicitation=None)):
            with self.subTest(capabilities=capabilities):
                self.assertIsNone(self.ask(make_ctx(capabilities=capabilities)))
        self.assertIsNone(self.ask(make_ctx()), "a context that cannot report capabilities")

    def test_nobody_is_asked_when_the_switch_is_already_on_or_agents_are_paused(self) -> None:
        ctx = make_ctx(capabilities=elicitation())
        self.policy.update(lambda p: setattr(p, "manage_all_vms", True))
        self.assertIsNone(self.ask(ctx))
        self.policy.update(lambda p: (setattr(p, "manage_all_vms", False), setattr(p, "agents_paused", True)))
        self.assertIsNone(self.ask(ctx))

    def test_agents_inside_a_vm_and_unauthenticated_callers_are_never_asked(self) -> None:
        token = self.enable_inside(UBUNTU)
        inside = bearer(token)
        inside.client_capabilities = elicitation()
        self.assertIsNone(self.ask(inside))
        stranger = bearer("garbage")
        stranger.client_capabilities = elicitation()
        self.assertIsNone(self.ask(stranger))

    def test_the_host_token_counts_as_an_agent_on_the_mac(self) -> None:
        self.write_host_token()
        ctx = bearer(HOST_TOKEN)
        ctx.client_capabilities = elicitation()
        self.assertIsNotNone(self.ask(ctx))

    def test_the_test_switch_silences_the_question(self) -> None:
        with mock.patch.dict(os.environ, {"PARALLELS_MCP_NO_ELICIT": "1"}):
            self.assertIsNone(self.ask(make_ctx(capabilities=elicitation())))

    def test_a_context_that_raises_when_asked_for_capabilities_is_not_asked(self) -> None:
        class Broken(SimpleNamespace):
            @property
            def client_capabilities(self) -> Any:
                raise RuntimeError("no session")

        ctx = Broken(headers=None, session=SimpleNamespace(client_params=None))
        self.assertIsNone(self.ask(ctx))


# ================================================================================================
# Auto-checkpoint
# ================================================================================================


class AutoCheckpointTests(GateTestCase):
    def enable(self, uuid: str = UBUNTU, **changes: Any) -> None:
        self.policy.update_vm(uuid, auto_checkpoint=True, **changes)

    async def test_a_mutating_call_takes_a_snapshot_first_when_enabled(self) -> None:
        self.enable()
        await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        ((uuid, name, description),) = self.snapshots.created
        self.assertEqual(uuid, UBUNTU)
        self.assertRegex(name, r"^Agent checkpoint \d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertEqual(description, AUTO_CHECKPOINT_DESCRIPTION)
        (event,) = self.events()
        self.assertEqual((event["action"], event["ok"], event["source"], event["vm"]), ("auto_checkpoint", True, "mac", UBUNTU))
        self.assertIn(name, event["summary"])

    async def test_it_happens_once_per_vm_per_process(self) -> None:
        self.enable()
        for capability in ("exec", "input", "files", "exec"):
            await self.gate.target(make_ctx(), "Ubuntu Dev", capability)
        self.assertEqual(len(self.snapshots.created), 1)
        again = self.make_gate()  # a new process: a new session
        await again.target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertEqual(len(self.snapshots.created), 2)

    async def test_each_agent_session_of_the_daemon_gets_its_own_checkpoint(self) -> None:
        self.enable(inside_agent=True)
        token = self.policy.load().vm(UBUNTU).token
        first = make_ctx({"authorization": f"Bearer {token}", "mcp-session-id": "a1"})
        second = make_ctx({"authorization": f"Bearer {token}", "mcp-session-id": "b2"})
        await self.gate.target(first, None, "exec")
        await self.gate.target(first, None, "files")  # same session: no second snapshot
        await self.gate.target(second, None, "exec")  # a new agent session on the same VM
        self.assertEqual(len(self.snapshots.created), 2)

    async def test_read_only_calls_take_no_checkpoint(self) -> None:
        self.enable()
        await self.gate.target(make_ctx(), "Ubuntu Dev", "files", read_only=True)  # e.g. vm_read_file
        await self.gate.target(make_ctx(), "Ubuntu Dev", "exec", read_only=True)  # e.g. vm_job_status
        self.assertEqual(self.snapshots.created, [])
        await self.gate.target(make_ctx(), "Ubuntu Dev", "files")  # vm_write_file
        self.assertEqual(len(self.snapshots.created), 1)

    async def test_each_vm_gets_its_own_checkpoint(self) -> None:
        self.enable(UBUNTU)
        self.enable(WINDOWS)
        await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        await self.gate.target(make_ctx(), "Windows 11", "exec")
        self.assertEqual([c[0] for c in self.snapshots.created], [UBUNTU, WINDOWS])

    async def test_nothing_is_taken_unless_the_vm_opted_in(self) -> None:
        await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertEqual(self.snapshots.created, [])
        self.assertEqual(self.events(), [])

    async def test_only_changing_actions_trigger_it(self) -> None:
        self.enable()
        for capability in ("screen", "power", "snapshot"):
            with self.subTest(capability=capability):
                await self.gate.target(make_ctx(), "Ubuntu Dev", capability)
        self.assertEqual(self.snapshots.created, [])
        self.assertEqual(MUTATING, {"input", "exec", "admin", "files", "clipboard", "signin"})

    async def test_every_mutating_capability_triggers_it(self) -> None:
        for capability in sorted(MUTATING):
            with self.subTest(capability=capability):
                snapshots, gate_ = FakeSnapshots(), None
                gate_ = self.make_gate(snapshots=snapshots)
                self.enable()
                await gate_.target(make_ctx(), "Ubuntu Dev", capability)
                self.assertEqual(len(snapshots.created), 1)

    async def test_a_screen_only_first_call_does_not_use_up_the_checkpoint(self) -> None:
        self.enable()
        await self.gate.target(make_ctx(), "Ubuntu Dev", "screen")
        await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertEqual(len(self.snapshots.created), 1)

    async def test_a_refused_call_takes_no_snapshot(self) -> None:
        self.enable(agent_control=False)
        with self.assertRaises(AgentControlError):
            await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertEqual(self.snapshots.created, [])

    async def test_a_failed_snapshot_is_logged_and_never_blocks_the_agent(self) -> None:
        self.enable()
        self.snapshots.create_error = RuntimeError("disk full")
        target = await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertEqual(target.uuid, UBUNTU)
        (event,) = self.events()
        self.assertEqual((event["action"], event["ok"], event["error"]), ("auto_checkpoint", False, "disk full"))
        await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertEqual(len(self.events()), 2, "retried once, on the next change")
        for _ in range(3):
            await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertEqual(len(self.events()), 2, "and then given up for the session, not retried on every call")

    async def test_a_snapshot_that_works_on_the_retry_counts(self) -> None:
        self.enable()
        self.snapshots.create_error = RuntimeError("busy")
        await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        self.snapshots.create_error = None
        await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertEqual([e["ok"] for e in self.events()], [False, True])

    async def test_concurrent_first_changes_wait_for_the_one_snapshot(self) -> None:
        self.enable()
        started, release = asyncio.Event(), asyncio.Event()
        original = self.snapshots.create

        async def slow_create(*args: Any, **kwargs: Any) -> Any:
            started.set()
            await release.wait()
            return await original(*args, **kwargs)

        self.snapshots.create = slow_create  # type: ignore[method-assign]
        first = asyncio.create_task(self.gate.target(make_ctx(), "Ubuntu Dev", "exec"))
        await started.wait()
        second = asyncio.create_task(self.gate.target(make_ctx(), "Ubuntu Dev", "files"))
        await asyncio.sleep(0.05)
        self.assertFalse(second.done(), "the second change must not run before the snapshot exists")
        release.set()
        await asyncio.gather(first, second)
        self.assertEqual(len(self.snapshots.created), 1)

    async def test_the_log_names_inside_agents_by_their_scope(self) -> None:
        token = self.enable_inside(UBUNTU, auto_checkpoint=True)
        await self.gate.target(bearer(token, "codex"), "Ubuntu Dev", "exec")
        event = self.events()[0]
        self.assertEqual((event["source"], event["client"]), (f"inside:{UBUNTU}", "codex"))

    async def test_a_destructive_checkpoint_is_separate_from_the_session_one(self) -> None:
        self.enable()
        target = await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        await self.gate.checkpoint_before_destructive(target, "force stop")
        self.assertEqual(len(self.snapshots.created), 2)
        self.assertEqual(self.snapshots.created[1][2], "VMBridge checkpoint before force stop.")
        self.assertTrue(self.events()[-1]["ok"])

    async def test_a_destructive_checkpoint_is_skipped_unless_the_vm_opted_in(self) -> None:
        target = await self.gate.target(make_ctx(), "Ubuntu Dev", "power")
        await self.gate.checkpoint_before_destructive(target, "restart")
        self.assertEqual(self.snapshots.created, [])

    async def test_a_failed_destructive_checkpoint_is_raised(self) -> None:
        self.enable()
        target = await self.gate.target(make_ctx(), "Ubuntu Dev", "screen")
        self.snapshots.create_error = RuntimeError("disk full")
        with self.assertRaises(RuntimeError):
            await self.gate.checkpoint_before_destructive(target, "snapshot revert")
        event = self.events()[-1]
        self.assertEqual((event["action"], event["ok"], event["error"]), ("auto_checkpoint", False, "disk full"))

    def snap(self, n: int, *, name: str | None = None, current: bool = False) -> Snapshot:
        return Snapshot(id=f"s{n}", name=name or f"Agent checkpoint 2026-01-0{n} 10:00:00", date=f"2026-01-0{n} 10:00:00", current=current)

    async def test_old_checkpoints_are_pruned_down_to_the_configured_number(self) -> None:
        self.enable()
        self.snapshots.existing = [self.snap(n) for n in range(1, 7)]  # six already, newest is s6
        await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertEqual([sid for _, sid in self.snapshots.deleted], ["s1", "s2", "s3"], "keeps the newest 3 (the default)")

    async def test_the_number_kept_is_configurable_and_at_least_one(self) -> None:
        self.enable()
        self.policy.update(lambda p: setattr(p, "auto_checkpoint_keep", 5))
        self.snapshots.existing = [self.snap(n) for n in range(1, 7)]
        await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertEqual([sid for _, sid in self.snapshots.deleted], ["s1"])
        self.snapshots.deleted.clear()
        self.policy.update(lambda p: setattr(p, "auto_checkpoint_keep", 0))
        await self.make_gate().target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertEqual([sid for _, sid in self.snapshots.deleted], ["s1", "s2", "s3", "s4", "s5"], "zero is treated as one")

    async def test_pruning_ignores_other_snapshots_and_the_current_one(self) -> None:
        self.enable()
        self.snapshots.existing = [
            self.snap(1, current=True),
            self.snap(2),
            self.snap(3),
            self.snap(4),
            self.snap(5),
            self.snap(6, name="Before the big upgrade"),
            self.snap(7, name="agent checkpoint lower case"),
        ]
        await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertEqual([sid for _, sid in self.snapshots.deleted], ["s2"], "s1 is current and kept; user snapshots are never touched")

    async def test_a_failing_delete_does_not_stop_the_others(self) -> None:
        self.enable()
        self.snapshots.existing = [self.snap(n) for n in range(1, 7)]
        self.snapshots.delete_error = RuntimeError("busy")
        target = await self.gate.target(make_ctx(), "Ubuntu Dev", "exec")
        self.assertEqual(target.uuid, UBUNTU)
        self.assertEqual(len(self.events()), 1)
        self.assertTrue(self.events()[0]["ok"], "the checkpoint itself succeeded")


# ================================================================================================
# Auditing
# ================================================================================================


class AuditTests(GateTestCase):
    async def target(self) -> Target:
        return await self.gate.target(make_ctx(client="claude-code"), "Ubuntu Dev", "screen")

    async def test_a_successful_action_is_logged_with_its_duration(self) -> None:
        target = await self.target()
        async with self.gate.audit(target, "vm_click", "click (10, 20)", detail={"x": 10}):
            await asyncio.sleep(0.03)
        started, event = self.events()
        self.assertEqual(started["detail"]["phase"], "started")
        self.assertEqual(started["duration_ms"], 0)
        self.assertNotIn("ok", started)
        self.assertEqual(
            (event["source"], event["action"], event["summary"], event["ok"], event["vm"], event["vm_name"], event["client"], event["detail"]),
            ("mac", "vm_click", "click (10, 20)", True, UBUNTU, "Ubuntu Dev", "claude-code", {"x": 10}),
        )
        self.assertGreaterEqual(event["duration_ms"], 25)
        self.assertNotIn("error", event)

    async def test_a_failing_action_is_logged_and_the_error_propagates(self) -> None:
        target = await self.target()
        with self.assertRaisesRegex(RuntimeError, "boom"):
            async with self.gate.audit(target, "vm_run", "ls"):
                raise RuntimeError("boom")
        _started, event = self.events()
        self.assertEqual((event["ok"], event["error"], event["action"]), (False, "boom", "vm_run"))
        self.assertIn("duration_ms", event)

    async def test_the_same_exception_object_reaches_the_caller(self) -> None:
        target = await self.target()
        failure = ValueError("specific")
        with self.assertRaises(ValueError) as caught:
            async with self.gate.audit(target, "x", "y"):
                raise failure
        self.assertIs(caught.exception, failure)

    async def test_each_action_writes_a_started_row_and_a_finished_row(self) -> None:
        target = await self.target()
        async with self.gate.audit(target, "a", "first"):
            pass
        with self.assertRaises(KeyError):
            async with self.gate.audit(target, "b", "second"):
                raise KeyError("k")
        self.assertEqual([e["summary"] for e in self.events()], ["first", "first", "second", "second"])
        self.assertEqual([e["detail"]["phase"] for e in self.events() if e.get("detail")], ["started", "started"])

    async def test_inside_agents_are_logged_under_their_scope(self) -> None:
        token = self.enable_inside(UBUNTU)
        target = await self.gate.target(bearer(token, "codex"), "Ubuntu Dev", "screen")
        async with self.gate.audit(target, "vm_screenshot", "screenshot"):
            pass
        event = self.events()[0]
        self.assertEqual((event["source"], event["client"]), (f"inside:{UBUNTU}", "codex"))

    async def test_a_log_that_cannot_be_written_does_not_break_the_action(self) -> None:
        broken = self.make_gate(log=ActivityLog(self.home / "no-such-dir" / "activity.jsonl"))
        target = await broken.target(make_ctx(), "Ubuntu Dev", "screen")
        async with broken.audit(target, "vm_click", "click"):
            result = "done"
        self.assertEqual(result, "done")


class RecordDeniedTests(GateTestCase):
    def test_a_refusal_is_logged_for_the_caller(self) -> None:
        self.gate.record_denied(make_ctx(client="codex"), "Ubuntu Dev", "vm_run", AgentControlError("Agent control is turned off"))
        (event,) = self.events()
        self.assertEqual(
            (event["source"], event["action"], event["summary"], event["ok"], event["error"], event["vm_name"], event["client"]),
            ("mac", "vm_run", "refused", False, "Agent control is turned off", "Ubuntu Dev", "codex"),
        )
        self.assertIsNone(event["vm"], "the VM may not even have resolved")

    def test_an_inside_agent_is_logged_under_its_scope(self) -> None:
        token = self.enable_inside(UBUNTU)
        self.gate.record_denied(bearer(token), "Windows 11", "vm_run", AgentControlError("only its own VM"))
        self.assertEqual(self.events()[0]["source"], f"inside:{UBUNTU}")

    def test_an_unauthenticated_caller_is_logged_as_the_mac(self) -> None:
        self.gate.record_denied(bearer("garbage"), None, "vm_run", AgentControlError("needs a token"))
        (event,) = self.events()
        self.assertEqual((event["source"], event["vm_name"], event["error"]), ("mac", None, "needs a token"))

    def test_any_error_type_can_be_recorded(self) -> None:
        self.gate.record_denied(make_ctx(), "x", "vm_run", ValueError("odd"))
        self.assertEqual(self.events()[0]["error"], "odd")


# ================================================================================================
# Replies with a screenshot
# ================================================================================================


class ReplyTests(GateTestCase):
    async def target(self) -> Target:
        return await self.gate.target(make_ctx(), "Ubuntu Dev", "screen")

    def parse(self, result: Any) -> tuple[str, dict[str, Any], list[Any]]:
        first, *rest = result.content
        self.assertIsInstance(first, TextContent)
        head, _, tail = first.text.partition("\n")
        return head, (json.loads(tail) if tail else {}), rest

    async def test_a_plain_reply_is_just_text(self) -> None:
        result = await self.gate.reply(await self.target(), "Done.", screenshot=False)
        self.assertEqual([c.type for c in result.content], ["text"])
        self.assertEqual(result.content[0].text, "Done.")
        self.assertEqual(self.computer.calls, [])

    async def test_extra_data_follows_the_text_as_compact_json(self) -> None:
        result = await self.gate.reply(await self.target(), "Done.", screenshot=False, data={"exit_code": 0, "name": "x"})
        self.assertEqual(result.content[0].text, 'Done.\n{"exit_code": 0, "name": "x"}')

    async def test_a_screenshot_is_attached_as_an_image_block_with_its_coordinate_map(self) -> None:
        self.computer.shots = [shot(b"\x89PNG-frame")]
        result = await self.gate.reply(await self.target(), "Clicked.", screenshot=True)
        head, extra, images = self.parse(result)
        self.assertEqual(head, "Clicked.")
        self.assertEqual(extra, {"screenshot_size": [1280, 800], "screen_size": [2560, 1600], "scale": 0.5})
        (image,) = images
        self.assertIsInstance(image, ImageContent)
        self.assertEqual(image.mime_type, "image/png")
        self.assertEqual(base64.b64decode(image.data), b"\x89PNG-frame")

    async def test_the_screen_is_given_time_to_settle_before_the_picture_is_taken(self) -> None:
        target = await self.target()
        await self.gate.reply(target, "x", screenshot=True)
        self.assertEqual(self.computer.names, ["settle", "frame", "note_capture", "screenshot"])
        self.assertEqual(self.computer.calls[0], ("settle", (UBUNTU,), {"timeout_s": 3.0}))
        self.assertEqual(self.computer.calls[1][1], (UBUNTU,))
        self.assertEqual(self.computer.calls[3][1], (UBUNTU,))

    async def test_settle_false_takes_the_picture_straight_away(self) -> None:
        await self.gate.reply(await self.target(), "x", screenshot=True, settle=False)
        self.assertEqual(self.computer.names, ["note_capture", "screenshot"])

    async def test_the_size_limit_comes_from_the_policy_unless_overridden(self) -> None:
        target = await self.target()
        await self.gate.reply(target, "x", screenshot=True)
        self.assertEqual(self.computer.shots_taken()[-1]["max_size"], (1280, 800))
        self.policy.update(lambda p: (setattr(p, "screenshot_max_width", 800), setattr(p, "screenshot_max_height", 500)))
        await self.gate.reply(target, "x", screenshot=True)
        self.assertEqual(self.computer.shots_taken()[-1]["max_size"], (800, 500))
        await self.gate.reply(target, "x", screenshot=True, max_size=(320, 200))
        self.assertEqual(self.computer.shots_taken()[-1]["max_size"], (320, 200))
        self.assertEqual(self.gate.max_size(), (800, 500))

    async def test_extra_data_and_geometry_share_one_json_object(self) -> None:
        result = await self.gate.reply(await self.target(), "x", screenshot=True, data={"note": "hello"})
        _, extra, _ = self.parse(result)
        self.assertEqual(extra["note"], "hello")
        self.assertEqual(extra["screenshot_size"], [1280, 800])

    async def test_a_failed_capture_degrades_to_text_with_the_reason(self) -> None:
        self.computer.screenshot_error = RuntimeError("The VM is not running")
        result = await self.gate.reply(await self.target(), "Typed 5 characters.", screenshot=True, data={"typed": 5})
        head, extra, images = self.parse(result)
        self.assertEqual(head, "Typed 5 characters.")
        self.assertEqual(extra, {"typed": 5, "screenshot_error": "The VM is not running"})
        self.assertEqual(images, [])
        self.assertEqual(len(result.content), 1)

    async def test_a_failure_while_waiting_for_the_screen_also_degrades(self) -> None:
        self.computer.settle_error = RuntimeError("display link lost")
        result = await self.gate.reply(await self.target(), "x", screenshot=True)
        _, extra, images = self.parse(result)
        self.assertEqual(extra["screenshot_error"], "display link lost")
        self.assertEqual(images, [])

    async def test_a_reply_never_raises_because_of_the_screenshot(self) -> None:
        for error in (RuntimeError("x"), ValueError("y"), KeyError("z"), OSError("w")):
            with self.subTest(error=type(error).__name__):
                self.computer.screenshot_error = error
                result = await self.gate.reply(await self.target(), "x", screenshot=True)
                self.assertIn("screenshot_error", result.content[0].text)

    async def test_large_pngs_are_re_taken_as_jpegs(self) -> None:
        big = shot(b"x" * (MAX_PNG_BYTES + 1))
        small_jpeg = shot(b"\xff\xd8jpeg", "image/jpeg")
        self.computer.shots = [big, small_jpeg]
        result = await self.gate.reply(await self.target(), "x", screenshot=True)
        _, _, (image,) = self.parse(result)
        self.assertEqual(image.mime_type, "image/jpeg")
        taken = self.computer.shots_taken()
        self.assertEqual([t["image_format"] for t in taken], ["png", "jpeg"])
        self.assertEqual(taken[1]["quality"], 82)

    async def test_a_png_at_the_limit_stays_a_png(self) -> None:
        self.computer.shots = [shot(b"x" * MAX_PNG_BYTES)]
        result = await self.gate.reply(await self.target(), "x", screenshot=True)
        _, _, (image,) = self.parse(result)
        self.assertEqual(image.mime_type, "image/png")
        self.assertEqual(len(self.computer.shots_taken()), 1)

    async def test_if_the_jpeg_retake_fails_the_png_is_kept(self) -> None:
        big = shot(b"x" * (MAX_PNG_BYTES + 5))

        calls = {"n": 0}

        async def flaky(uuid: str, **kwargs: Any) -> Shot:
            calls["n"] += 1
            if calls["n"] == 1:
                return big
            raise RuntimeError("encoder failed")

        self.computer.screenshot = flaky  # type: ignore[method-assign]
        result = await self.gate.reply(await self.target(), "x", screenshot=True)
        _, extra, (image,) = self.parse(result)
        self.assertEqual(image.mime_type, "image/png")
        self.assertNotIn("screenshot_error", extra)


class CaptureForModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_small_png_is_returned_as_is(self) -> None:
        computer = FakeComputer()
        result = await capture_for_model(computer, UBUNTU, (1280, 800))
        self.assertEqual(result.mime_type, "image/png")
        self.assertEqual(computer.shots_taken(), [{"max_size": (1280, 800), "image_format": "png", "region": None}])

    async def test_a_jpeg_result_is_never_re_taken(self) -> None:
        computer = FakeComputer()
        computer.shots = [shot(b"x" * (MAX_PNG_BYTES * 2), "image/jpeg")]
        await capture_for_model(computer, UBUNTU, (1280, 800), image_format="jpeg")
        self.assertEqual(len(computer.shots_taken()), 1)

    async def test_the_region_is_passed_on_both_times(self) -> None:
        computer = FakeComputer()
        computer.shots = [shot(b"x" * (MAX_PNG_BYTES + 1)), shot(b"j", "image/jpeg")]
        await capture_for_model(computer, UBUNTU, (640, 400), region=[1, 2, 3, 4])
        self.assertEqual([t["region"] for t in computer.shots_taken()], [[1, 2, 3, 4], [1, 2, 3, 4]])

    async def test_failures_of_the_first_capture_propagate(self) -> None:
        computer = FakeComputer()
        computer.screenshot_error = RuntimeError("no display")
        with self.assertRaisesRegex(RuntimeError, "no display"):
            await capture_for_model(computer, UBUNTU, (1280, 800))

    async def test_a_full_screenshot_records_the_grid_the_agent_saw(self) -> None:
        computer = FakeComputer()
        computer.shots = [shot()]
        await capture_for_model(computer, UBUNTU, (1280, 800))
        self.assertEqual(computer.grids, [(UBUNTU, Geometry(2560, 1600, 1280, 800))])

    async def test_a_zoomed_screenshot_does_not_change_the_grid(self) -> None:
        computer = FakeComputer()
        await capture_for_model(computer, UBUNTU, (640, 400), region=[1, 2, 3, 4])
        self.assertEqual(computer.grids, [])

    async def test_a_jpeg_retake_is_still_one_counted_capture(self) -> None:
        computer = FakeComputer()
        computer.shots = [shot(b"x" * (MAX_PNG_BYTES + 1)), shot(b"j", "image/jpeg")]
        await capture_for_model(computer, UBUNTU, (1280, 800))
        self.assertEqual(computer.names.count("note_capture"), 1)
        self.assertEqual(len(computer.shots_taken()), 2)

    async def test_the_rate_limit_stops_before_any_frame_is_taken(self) -> None:
        computer = FakeComputer()

        def refuse(uuid: str, *, now: float | None = None) -> None:
            raise CaptureRateError("Too many screen captures for this VM (90 in the last minute).")

        computer.note_capture = refuse  # type: ignore[method-assign]
        with self.assertRaises(CaptureRateError):
            await capture_for_model(computer, UBUNTU, (1280, 800))
        self.assertEqual(computer.shots_taken(), [])


class SmallHelperTests(unittest.TestCase):
    def test_image_block_is_base64_with_the_shots_mime_type(self) -> None:
        block = image_block(shot(b"\x00\x01\x02binary", "image/jpeg"))
        self.assertEqual((block.type, block.mime_type), ("image", "image/jpeg"))
        self.assertEqual(base64.b64decode(block.data), b"\x00\x01\x02binary")
        self.assertTrue(block.data.isascii())

    def test_the_png_limit_is_350_kb(self) -> None:
        self.assertEqual(MAX_PNG_BYTES, 350_000)

    def test_session_id_is_the_audit_session(self) -> None:
        self.assertEqual(session_id(), SESSION_ID)
        self.assertEqual(gate.session_id(), SESSION_ID)


# ================================================================================================
# Progress heartbeat
# ================================================================================================


class HeartbeatTests(unittest.IsolatedAsyncioTestCase):
    class Ctx:
        def __init__(self, fail_after: int | None = None) -> None:
            self.calls: list[tuple[Any, ...]] = []
            self.fail_after = fail_after

        async def report_progress(self, *args: Any) -> None:
            self.calls.append(args)
            if self.fail_after is not None and len(self.calls) >= self.fail_after:
                raise RuntimeError("client went away")

    async def test_progress_is_reported_while_the_block_runs(self) -> None:
        ctx = self.Ctx()
        async with heartbeat(ctx, "Downloading", interval_s=0.01):
            await asyncio.sleep(0.15)
        self.assertGreaterEqual(len(ctx.calls), 3)
        counts = [call[0] for call in ctx.calls]
        self.assertEqual(counts, list(range(1, len(counts) + 1)))
        self.assertTrue(all(call[1] is None for call in ctx.calls), "the total is unknown")
        self.assertTrue(all(call[2].startswith("Downloading (") and call[2].endswith("s)") for call in ctx.calls))

    async def test_nothing_is_reported_before_the_first_interval(self) -> None:
        ctx = self.Ctx()
        async with heartbeat(ctx, "x", interval_s=5.0):
            await asyncio.sleep(0.05)
        self.assertEqual(ctx.calls, [])

    async def test_the_reports_stop_when_the_block_ends(self) -> None:
        ctx = self.Ctx()
        async with heartbeat(ctx, "x", interval_s=0.01):
            await asyncio.sleep(0.06)
        seen = len(ctx.calls)
        await asyncio.sleep(0.1)
        self.assertEqual(len(ctx.calls), seen)

    async def test_the_elapsed_seconds_are_in_the_message(self) -> None:
        real_sleep = asyncio.sleep

        async def instant(delay: float, *args: Any, **kwargs: Any) -> None:
            await real_sleep(0)  # time passes without waiting

        ctx = self.Ctx()
        with mock.patch("asyncio.sleep", new=instant):
            async with heartbeat(ctx, "Working", interval_s=20.0):
                await real_sleep(0.02)
        self.assertEqual([call[2] for call in ctx.calls[:3]], ["Working (20s)", "Working (40s)", "Working (60s)"])

    async def test_a_client_that_went_away_ends_the_heartbeat_quietly(self) -> None:
        ctx = self.Ctx(fail_after=2)
        async with heartbeat(ctx, "x", interval_s=0.01):
            await asyncio.sleep(0.1)
        self.assertEqual(len(ctx.calls), 2, "no more attempts after a failure")

    async def test_errors_in_the_block_propagate_and_stop_the_heartbeat(self) -> None:
        ctx = self.Ctx()
        with self.assertRaisesRegex(RuntimeError, "boom"):
            async with heartbeat(ctx, "x", interval_s=0.01):
                await asyncio.sleep(0.03)
                raise RuntimeError("boom")
        seen = len(ctx.calls)
        await asyncio.sleep(0.05)
        self.assertEqual(len(ctx.calls), seen)

    async def test_a_context_without_progress_support_is_harmless(self) -> None:
        async with heartbeat(SimpleNamespace(), "x", interval_s=0.01):
            await asyncio.sleep(0.05)


if __name__ == "__main__":
    unittest.main()


class RequireTests(GateTestCase):
    async def test_a_second_capability_is_checked_by_the_same_rules(self) -> None:
        target = await self.gate.target(make_ctx(), "Ubuntu Dev", "input")
        await self.gate.require(target, "clipboard")
        self.policy.update_vm(UBUNTU, paused=True)
        with self.assertRaisesRegex(AgentControlError, "taken back control"):
            await self.gate.require(target, "clipboard")

    async def test_on_windows_clipboard_and_files_need_administrator_commands(self) -> None:
        target = await self.gate.target(make_ctx(), "Windows 11", "input")
        await self.gate.require(target, "clipboard")  # allowed while administrator commands are on
        self.policy.update_vm(target.uuid, admin_exec=False)
        for capability in ("clipboard", "files", "exec"):
            with self.subTest(capability=capability):
                with self.assertRaisesRegex(AgentControlError, "Administrator commands are turned off"):
                    await self.gate.require(target, capability)
        await self.gate.require(target, "input")  # keyboard and mouse never need it


class RefusalLogTargetTests(GateTestCase):
    async def test_a_refusal_is_filed_under_the_vm_it_was_about(self) -> None:
        self.assertEqual(await self.gate.vm_for_log(make_ctx(), "Ubuntu Dev"), UBUNTU)
        self.assertIsNone(await self.gate.vm_for_log(make_ctx(), "No Such VM"))

    async def test_an_inside_agent_is_filed_under_its_own_vm_whatever_it_asked_for(self) -> None:
        token = self.enable_inside(UBUNTU)
        self.assertEqual(await self.gate.vm_for_log(bearer(token), "Windows 11"), UBUNTU)


class DestructiveApprovalTests(GateTestCase):
    def asking(self):
        return mock.patch.dict(os.environ, {"PARALLELS_MCP_NO_ELICIT": "", "VMBRIDGE_NO_ELICIT": ""})

    async def test_there_is_no_question_unless_the_vm_opts_in(self) -> None:
        with self.asking():
            self.assertIsNone(await self.gate.destructive_question(make_ctx(capabilities=elicitation()), "Ubuntu Dev", "force stop this VM"))

    async def test_the_question_names_the_vm_and_the_action(self) -> None:
        self.policy.update_vm(UBUNTU, confirm_destructive=True)
        with self.asking():
            question = await self.gate.destructive_question(make_ctx(capabilities=elicitation()), "Ubuntu Dev", "force stop this VM")
        self.assertIn("Ubuntu Dev", question or "")
        self.assertIn("force stop this VM", question or "")

    async def test_the_test_switch_asks_nothing(self) -> None:
        self.policy.update_vm(UBUNTU, confirm_destructive=True)
        self.assertIsNone(await self.gate.destructive_question(make_ctx(capabilities=elicitation()), "Ubuntu Dev", "force stop this VM"))

    async def test_a_missing_prompt_is_a_refusal(self) -> None:
        self.policy.update_vm(UBUNTU, confirm_destructive=True)
        target = Target(uuid=UBUNTU, name="Ubuntu Dev", scope=Scope("mac"), client="claude-code")
        with self.assertRaisesRegex(AgentControlError, "asks for approval"):
            self.gate.require_destructive_approval(target, None, "force stop")

    async def test_an_allow_from_the_mac_agent_is_enough(self) -> None:
        self.policy.update_vm(UBUNTU, confirm_destructive=True)
        target = Target(uuid=UBUNTU, name="Ubuntu Dev", scope=Scope("mac"), client="claude-code")
        self.gate.require_destructive_approval(target, consent("allow"), "force stop")
        self.assertEqual(self.events()[-1]["action"], "permission")

    async def test_an_inside_agent_cannot_approve_itself(self) -> None:
        self.policy.update_vm(UBUNTU, confirm_destructive=True)
        target = Target(uuid=UBUNTU, name="Ubuntu Dev", scope=Scope("inside", UBUNTU), client=None)
        with self.assertRaisesRegex(AgentControlError, "inside the VM"):
            self.gate.require_destructive_approval(target, consent("allow"), "revert to a snapshot")

    async def test_the_switch_off_does_not_ask_or_refuse(self) -> None:
        target = Target(uuid=UBUNTU, name="Ubuntu Dev", scope=Scope("mac"), client=None)
        self.gate.require_destructive_approval(target, None, "force stop")
        self.assertEqual(self.events(), [])
