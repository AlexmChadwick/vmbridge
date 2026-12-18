"""Shared plumbing for every MCP tool: who is calling, are they allowed, what
happened (activity log), and the standard "action + fresh screenshot" reply."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import os
import time
from typing import Any, AsyncIterator, Literal

from mcp_types import CallToolResult, ImageContent, TextContent
from pydantic import BaseModel, Field

from .audit import SESSION_ID, ActivityLog
from .computer import ComputerService, Geometry, Shot
from .policy import AgentControlError, Capability, PolicyStore, Scope, tokens_match
from .snapshots import SnapshotService
from .vm import VmService

logger = logging.getLogger("parallels_mcp.gate")


class AuditSpan:
    """What an audited call returns, so the log can record a failed result that did not raise."""

    def __init__(self) -> None:
        self.result: Any = None
        self.ok: bool | None = None
        self.error: str | None = None

    def note(self, result: Any) -> None:
        from .limits import outcome_error, outcome_ok

        self.result = result
        self.ok = outcome_ok(result)
        if self.ok is False:
            self.error = outcome_error(result)

AUTO_CHECKPOINT_DESCRIPTION = "Automatic snapshot taken before an agent session (VMBridge)"
MUTATING = {"input", "exec", "admin", "files", "clipboard", "signin"}
WINDOWS_SYSTEM_CAPABILITIES = {"exec", "files", "clipboard"}


@dataclass(frozen=True, slots=True)
class Target:
    uuid: str
    name: str
    scope: Scope
    client: str | None


def _client_name(ctx: Any) -> str | None:
    try:
        params = ctx.session.client_params
        name = params.client_info.name if params and params.client_info else None
        return str(name) if name else None
    except Exception:
        return None


def _bearer(ctx: Any) -> str | None:
    try:
        headers = ctx.headers
    except Exception:
        return None
    if not headers:
        return None
    value = headers.get("authorization") or headers.get("Authorization") or ""
    if value.lower().startswith("bearer "):
        return value[7:].strip()
    return None


def _session_key(ctx: Any) -> str:
    """Which agent session a call belongs to: its MCP session over HTTP (the daemon
    serves many), else this process (a stdio server serves one)."""

    try:
        headers = ctx.headers
    except Exception:
        headers = None
    session = (headers or {}).get("mcp-session-id") if headers else None
    return f"http:{session}" if session else "process"


def _host_token() -> str | None:
    from .paths import daemon_info_path

    try:
        info = json.loads(daemon_info_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    token = info.get("host_token") if isinstance(info, dict) else None
    return token if isinstance(token, str) else None


class Consent(BaseModel):
    """Schema of the in-client permission prompt."""

    decision: Literal["allow_once", "allow_always", "deny"] = Field(
        description="allow_once: just this request. allow_always: turn on 'manage all VMs'. deny: refuse."
    )


class DestructiveConsent(BaseModel):
    """Schema of the prompt before a force stop or snapshot revert."""

    decision: Literal["allow", "deny"] = Field(
        description="allow: do this one destructive action. deny: refuse."
    )


class Gate:
    """Resolves the caller and target VM for a tool call and enforces policy."""

    def __init__(
        self,
        *,
        vms: VmService,
        policy: PolicyStore,
        log: ActivityLog,
        computer: ComputerService,
        snapshots: SnapshotService,
        default_vm: str | None = None,
    ) -> None:
        self.vms = vms
        self.policy = policy
        self.log = log
        self.computer = computer
        self.snapshots = snapshots
        self.default_vm = default_vm
        self._checkpointed: set[tuple[str, str]] = set()  # (vm uuid, agent session)
        self._checkpoint_failures: dict[tuple[str, str], int] = {}
        self._checkpoint_locks: dict[str, asyncio.Lock] = {}
        self._announced: set[str] = set()
        self.http_only = False  # set by the daemon

    # -- caller ---------------------------------------------------------------------

    def scope(self, ctx: Any) -> Scope:
        token = _bearer(ctx)
        client = _client_name(ctx)
        headers = None
        try:
            headers = ctx.headers
        except Exception:
            headers = None
        if headers is None:
            if self.http_only:
                # In the daemon every request arrives over HTTP; a request without
                # headers is not one we can attribute, so it gets nothing.
                raise AgentControlError("This MCP endpoint needs a valid bearer token.")
            return Scope("mac", client=client)  # stdio: the agent the user launched on this Mac
        if token:
            uuid = self.policy.vm_for_token(token)
            if uuid:
                return Scope("inside", vm_uuid=uuid, client=client)
            if tokens_match(token, _host_token()):
                return Scope("mac", client=client)
        raise AgentControlError("This MCP endpoint needs a valid bearer token.")

    # -- target -----------------------------------------------------------------------

    async def target(
        self, ctx: Any, vm: str | None, capability: Capability, *, consent: Any = None, read_only: bool = False
    ) -> Target:
        """Who is asking for which VM, checked against the policy.

        ``read_only``: the call only looks (reads a file, lists jobs) even though it needs
        a permission that can also change things, so it takes no auto-checkpoint.
        """

        scope = self.scope(ctx)
        if scope.kind == "inside":
            uuid = await self._inside_target(scope, vm)
            name = await self._name(uuid, fallback=uuid)
        else:
            name_or_uuid = vm or self.default_vm
            if not name_or_uuid:
                raise ValueError("Which VM? Pass vm (a name or UUID from vm_list).")
            uuid = await self.vms.resolve(name_or_uuid)
            name = await self._name(uuid, fallback=name_or_uuid)
        try:
            self.policy.check(scope, uuid, capability, vm_name=name)
            if capability in WINDOWS_SYSTEM_CAPABILITIES and await self.vms.os_family(uuid) == "windows":
                # Parallels runs every Windows guest command as SYSTEM, so these are
                # administrator actions whatever the agent asked for.
                self.policy.check(scope, uuid, "admin", vm_name=name)
        except AgentControlError:
            if not self.apply_consent(scope, capability, consent, vm_uuid=uuid, vm_name=name):
                raise
            # The approval replaces the global switch only: a VM the user put off-limits
            # (agent control off, paused) stays off-limits.
            self.policy.check(scope, uuid, capability, vm_name=name, grant_manage=True)
        if capability in MUTATING and not read_only:
            await self._maybe_checkpoint(uuid, name, scope, _session_key(ctx))
        return Target(uuid=uuid, name=name, scope=scope, client=scope.client)

    async def require(self, target: Target, capability: Capability) -> None:
        """Check one more capability for an already-resolved target, by the same rules
        as target() (on Windows, guest commands run as SYSTEM: administrator)."""

        self.policy.check(target.scope, target.uuid, capability, vm_name=target.name)
        if capability in WINDOWS_SYSTEM_CAPABILITIES and await self.vms.os_family(target.uuid) == "windows":
            self.policy.check(target.scope, target.uuid, "admin", vm_name=target.name)

    async def _inside_target(self, scope: Scope, vm: str | None) -> str:
        """An inside agent's VM. Any other name is refused without looking it up,
        so the reply cannot reveal which other VMs exist."""

        own = (scope.vm_uuid or "").strip("{}").lower()
        if not vm:
            return own
        wanted = vm.strip().strip("{}").lower()
        if wanted == own:
            return own
        own_name = await self._name(own, fallback="")
        if own_name and vm.strip() == own_name:
            return own
        raise AgentControlError("An agent inside a VM can only act on its own VM; omit vm or pass its own name.")

    async def _name(self, uuid: str, *, fallback: str) -> str:
        try:
            for vm in await self.vms.list_vms():
                if vm.uuid == uuid:
                    return vm.name
        except Exception:
            pass
        return fallback

    def _client_can_elicit(self, ctx: Any) -> bool:
        """True when this caller is a Mac agent whose client can show a form prompt."""

        if os.environ.get("VMBRIDGE_NO_ELICIT") or os.environ.get("PARALLELS_MCP_NO_ELICIT"):
            return False
        try:
            scope = self.scope(ctx)
        except AgentControlError:
            return False
        if scope.kind != "mac":
            return False
        try:
            caps = ctx.client_capabilities
            elicitation = getattr(caps, "elicitation", None) if caps is not None else None
        except Exception:
            return False
        if elicitation is None or (getattr(elicitation, "form", None) is None and getattr(elicitation, "url", None) is not None):
            return False
        return True

    def manage_question(self, ctx: Any) -> str | None:
        """The question to put to the human when "manage all VMs" is off, or None.

        Only for agents on the Mac, only when the client can show a form, and
        never while the user has paused agents.
        """

        if not self._client_can_elicit(ctx):
            return None
        policy = self.policy.load()
        if policy.manage_all_vms or policy.agents_paused:
            return None
        return (
            "An agent wants to manage VMs: create, clone, delete or reconfigure them, change port forwards or shared "
            "folders, or delete snapshots. Allow agents on this Mac to manage all VMs?"
        )

    async def manage_vm_question(self, ctx: Any, vm: str | None) -> str | None:
        """manage_question for a call about one existing VM: names it, and asks nothing
        when that VM is off-limits anyway (agent control off, or paused), since no answer
        could allow the call; the tool then says why."""

        question = self.manage_question(ctx)
        name_or_uuid = vm or self.default_vm
        if not question or not name_or_uuid:
            return question
        try:
            uuid = await self.vms.resolve(name_or_uuid)
        except Exception:
            return None  # the tool reports the unknown or ambiguous name
        policy = self.policy.load()
        if policy.vm(uuid).paused or not policy.agent_control(uuid):
            return None
        name = await self._name(uuid, fallback=name_or_uuid)
        return (
            f"An agent wants to change the VM {name!r}: clone, delete or reconfigure it, change its port forwards or "
            "shared folders, or delete its snapshots. Allow agents on this Mac to manage VMs?"
        )

    async def destructive_question(self, ctx: Any, vm: str | None, what: str) -> str | None:
        """The question before a force stop or snapshot revert, or None when this VM does not ask."""

        if not self._client_can_elicit(ctx):
            return None
        name_or_uuid = vm or self.default_vm
        if not name_or_uuid:
            return None
        try:
            uuid = await self.vms.resolve(name_or_uuid)
        except Exception:
            return None
        policy = self.policy.load()
        entry = policy.vm(uuid)
        if not entry.confirm_destructive or entry.paused or policy.agents_paused or not policy.agent_control(uuid):
            return None
        name = await self._name(uuid, fallback=name_or_uuid)
        return (
            f"An agent wants to {what} on {name!r}. This VM asks for approval before destructive actions. Allow this once?"
        )

    def require_destructive_approval(self, target: Target, consent: Any, what: str) -> None:
        """Refuse when this VM asks for a person and this call does not have an allow.

        No prompt is not approval. An agent inside the VM cannot show the prompt, so it
        cannot approve itself either.
        """

        if not self.policy.load().vm(target.uuid).confirm_destructive:
            return
        data = getattr(consent, "data", None)
        allowed = target.scope.kind == "mac" and getattr(data, "decision", None) == "allow"
        if allowed:
            self.log.record(
                source="user",
                action="permission",
                summary=f"Allowed {what} on {target.name} from the agent's prompt",
                ok=True,
                vm_uuid=target.uuid,
                vm_name=target.name,
                client=target.client,
            )
            return
        if target.scope.kind != "mac":
            where = (
                "An agent inside the VM cannot show that prompt. Turn the switch off on the VM page, or run: "
                f"vmbridge agent set {target.uuid} --confirm-destructive off"
            )
        else:
            where = (
                "Approve the prompt in the agent, or turn the switch off: "
                f"vmbridge agent set {target.uuid} --confirm-destructive off"
            )
        raise AgentControlError(
            f"{target.name} asks for approval before destructive actions ({what}). {where}"
        )

    def apply_consent(self, scope: Scope, capability: Capability, consent: Any, *, vm_uuid: str | None = None, vm_name: str | None = None) -> bool:
        """True when the human approved this call through an in-client prompt."""

        if capability != "manage" or scope.kind != "mac" or consent is None:
            return False
        data = getattr(consent, "data", None)
        decision = getattr(data, "decision", None)
        if decision not in {"allow_once", "allow_always"}:
            return False
        policy = self.policy.load()
        if policy.agents_paused or policy.manage_all_vms:
            return False
        if vm_uuid and policy.vm(vm_uuid).paused:
            return False  # the user took back control of this VM; a prompt must not undo that
        if decision == "allow_always":
            self.policy.update(lambda p: setattr(p, "manage_all_vms", True))
        self.log.record(
            source="user",
            action="permission",
            summary=f"Allowed managing VMs ({'always' if decision == 'allow_always' else 'this once'}) from the agent's prompt",
            ok=True,
            vm_uuid=vm_uuid,
            vm_name=vm_name,
            client=scope.client,
        )
        return True

    async def _maybe_checkpoint(self, uuid: str, name: str, scope: Scope, session: str = "process") -> None:
        """Snapshot before an agent session's first change to a VM (when the VM asks for it)."""

        key = (uuid, session)
        if key in self._checkpointed:
            return
        policy = self.policy.load()
        if not policy.vm(uuid).auto_checkpoint:
            return  # checked again on the next change, in case the user turns it on
        # Concurrent first changes wait for the one snapshot instead of racing past it.
        async with self._checkpoint_locks.setdefault(uuid, asyncio.Lock()):
            if key in self._checkpointed:
                return
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                await self.snapshots.create(uuid, f"Agent checkpoint {stamp}", AUTO_CHECKPOINT_DESCRIPTION)
            except Exception as exc:  # a failed checkpoint must not block the user's agent
                failures = self._checkpoint_failures.get(key, 0) + 1
                self._checkpoint_failures[key] = failures
                if failures >= 2:
                    self._checkpointed.add(key)  # retried once on the next change; then given up
                self.log.record(
                    source=scope.label, action="auto_checkpoint", summary="Snapshot before agent session failed",
                    ok=False, error=str(exc), vm_uuid=uuid, vm_name=name, client=scope.client,
                )
                return
            self._checkpointed.add(key)
            self.log.record(
                source=scope.label, action="auto_checkpoint", summary=f"Snapshot before agent session: Agent checkpoint {stamp}",
                ok=True, vm_uuid=uuid, vm_name=name, client=scope.client,
            )
            try:
                await self._prune_checkpoints(uuid, keep=max(1, policy.auto_checkpoint_keep))
            except Exception:
                pass

    async def checkpoint_before_destructive(self, target: Target, reason: str) -> None:
        """Snapshot immediately before a force stop, restart, or revert, when this VM opted in.

        The session checkpoint runs once, on the first ordinary change, and power
        calls do not take it. This runs on every destructive call. A failed snapshot
        is raised: the destructive action must not continue without the undo point.
        """

        policy = self.policy.load()
        if not policy.vm(target.uuid).auto_checkpoint:
            return
        reason = " ".join(reason.split())[:80] or "destructive action"
        async with self._checkpoint_locks.setdefault(target.uuid, asyncio.Lock()):
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                await self.snapshots.create(
                    target.uuid,
                    f"Agent checkpoint {stamp}",
                    f"VMBridge checkpoint before {reason}.",
                )
            except Exception as exc:
                self.log.record(
                    source=target.scope.label,
                    action="auto_checkpoint",
                    summary=f"Snapshot before {reason} failed",
                    ok=False,
                    error=str(exc),
                    vm_uuid=target.uuid,
                    vm_name=target.name,
                    client=target.client,
                )
                raise
            self.log.record(
                source=target.scope.label,
                action="auto_checkpoint",
                summary=f"Snapshot before {reason}: Agent checkpoint {stamp}",
                ok=True,
                vm_uuid=target.uuid,
                vm_name=target.name,
                client=target.client,
            )
            try:
                await self._prune_checkpoints(target.uuid, keep=max(1, policy.auto_checkpoint_keep))
            except Exception:
                pass

    async def _prune_checkpoints(self, uuid: str, *, keep: int) -> None:
        snaps = [s for s in await self.snapshots.list(uuid) if s.name.startswith("Agent checkpoint ")]
        snaps.sort(key=lambda s: s.date or "")
        for old in snaps[:-keep]:
            if old.current:
                continue
            try:
                await self.snapshots.delete(uuid, old.id)
            except Exception:
                pass

    # -- auditing -----------------------------------------------------------------------

    @asynccontextmanager
    async def audit(self, target: Target, action: str, summary: str, *, detail: dict[str, Any] | None = None) -> AsyncIterator["AuditSpan"]:
        """Log the call when it starts, then again when it finishes.

        A client that drops the call (its own timeout, then a server restart) still
        leaves the started row. ``span.note(result)`` records ``ok`` from the result's
        ``ok`` or ``returncode`` when the body returns a failure without raising.
        """

        from .limits import outcome_error, outcome_ok

        started_at = time.monotonic()
        started_detail = {"phase": "started", **(detail or {})}
        self.log.record(
            source=target.scope.label,
            action=action,
            summary=summary,
            ok=None,
            vm_uuid=target.uuid,
            vm_name=target.name,
            client=target.client,
            duration_ms=0,
            detail=started_detail,
        )
        span = AuditSpan()
        try:
            yield span
        except Exception as exc:
            try:
                exc._pmcp_logged = True  # type: ignore[attr-defined]  # so the tool wrapper does not log it twice
            except Exception:
                pass
            self.log.record(
                source=target.scope.label,
                action=action,
                summary=summary,
                ok=False,
                error=str(exc),
                vm_uuid=target.uuid,
                vm_name=target.name,
                client=target.client,
                duration_ms=int((time.monotonic() - started_at) * 1000),
                detail=detail,
            )
            raise
        ok = span.ok if span.ok is not None else outcome_ok(span.result)
        error = span.error
        if ok is False and not error and span.result is not None:
            error = outcome_error(span.result)
        self.log.record(
            source=target.scope.label,
            action=action,
            summary=summary,
            ok=ok,
            error=error,
            vm_uuid=target.uuid,
            vm_name=target.name,
            client=target.client,
            duration_ms=int((time.monotonic() - started_at) * 1000),
            detail=detail,
        )

    def record_denied(self, ctx: Any, vm: str | None, action: str, error: Exception, *, vm_uuid: str | None = None) -> None:
        try:
            scope = self.scope(ctx)
        except Exception:
            scope = Scope("mac")
        self.log.record(
            source=scope.label, action=action, summary="refused", ok=False, error=str(error), vm_uuid=vm_uuid, vm_name=vm,
            client=scope.client,
        )

    async def vm_for_log(self, ctx: Any, vm: str | None) -> str | None:
        """Which VM a refused call was about, so the refusal shows up under it (best effort).
        An agent inside a VM is filed under its own VM, whatever it asked for."""

        try:
            scope = self.scope(ctx)
            if scope.kind == "inside":
                return scope.vm_uuid
            name = vm or self.default_vm
            return await asyncio.wait_for(self.vms.resolve(name), timeout=5) if name else None
        except Exception:
            return None

    # -- replies --------------------------------------------------------------------------

    async def reply(
        self,
        target: Target,
        text: str,
        *,
        screenshot: bool,
        settle: bool = True,
        max_size: tuple[int, int] | None = None,
        data: dict[str, Any] | None = None,
    ) -> CallToolResult:
        content: list[Any] = []
        extra: dict[str, Any] = dict(data or {})
        if screenshot:
            try:
                if settle:
                    await self.computer.wait_until_settled(target.uuid, timeout_s=3.0)
                    await self.computer.wait_for_complete_frame(target.uuid)
                shot = await capture_for_model(self.computer, target.uuid, max_size or self.max_size())
                content.append(image_block(shot))
                extra.update(shot.geometry.describe())
                hint = await asleep_display_hint(self.computer, target.uuid)
                if hint:
                    extra["display_hint"] = hint
            except Exception as exc:
                extra["screenshot_error"] = str(exc)
        summary = text
        if extra:
            summary += "\n" + json.dumps(extra, separators=(", ", ": "))
        return CallToolResult(content=[TextContent(type="text", text=summary), *content])

    def max_size(self) -> tuple[int, int]:
        policy = self.policy.load()
        return (policy.screenshot_max_width, policy.screenshot_max_height)


@asynccontextmanager
async def heartbeat(ctx: Any, message: str, *, interval_s: float = 20.0) -> AsyncIterator[None]:
    """Send MCP progress notifications while a long tool call runs.

    Clients abort calls that go quiet (Claude Code: 5 min over HTTP); progress
    resets that idle timer. A no-op when the client sent no progress token.
    """

    import asyncio

    async def beat() -> None:
        count = 0
        while True:
            await asyncio.sleep(interval_s)
            count += 1
            try:
                await ctx.report_progress(count, None, f"{message} ({int(count * interval_s)}s)")
            except Exception:
                return

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()


MAX_PNG_BYTES = 350_000


async def capture_for_model(
    computer: ComputerService,
    uuid: str,
    max_size: tuple[int, int],
    region=None,
    image_format: str = "png",
    region_grid: Geometry | None = None,
) -> Shot:
    """A screenshot sized for a model: PNG unless that gets large, then JPEG."""

    zoom = {"region_grid": region_grid} if region is not None and region_grid is not None else {}
    computer.note_capture(uuid)
    shot = await computer.steady_screenshot(uuid, max_size=max_size, image_format=image_format, region=region, **zoom)
    if shot.mime_type == "image/png" and len(shot.data) > MAX_PNG_BYTES:
        try:
            # The frame just held still, so one JPEG capture of it is enough.
            shot = await computer.screenshot(uuid, max_size=max_size, image_format="jpeg", quality=82, region=region, **zoom)
        except Exception:
            pass
    if region is None:
        computer.remember_grid(uuid, shot.geometry)
    return shot


async def asleep_display_hint(computer: ComputerService, uuid: str) -> str | None:
    """A solid black frame with no bright pixels is usually a sleeping display.

    A text console is mostly black and still has bright glyphs, so it is not hinted.
    """

    try:
        black, bright = await computer.frame_stats(uuid)
    except Exception:
        return None
    if black < 0.98 or bright:
        return None
    return (
        "The screen is almost entirely black. The display may be asleep; move the mouse and take another screenshot."
    )


def image_block(shot: Shot) -> ImageContent:
    return ImageContent(type="image", data=base64.b64encode(shot.data).decode("ascii"), mime_type=shot.mime_type)


def session_id() -> str:
    return SESSION_ID
