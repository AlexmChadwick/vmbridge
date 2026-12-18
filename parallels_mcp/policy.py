"""Agent permissions: who may do what to which VM.

Permissions mapped onto Parallels:

* **Allow agent control of this VM** (per VM, on unless turned off). The agent may
  see the screen, use the keyboard and mouse, run commands, move files, use the
  clipboard, sign in, power the VM on and off, and take or revert snapshots.
* **Let agents on this Mac manage all VMs** (global, off until turned on). Adds
  creating, cloning, deleting and reconfiguring VMs and deleting snapshots.

Plus a per-VM pause and a global pause ("take back control"), and the "Agent Inside
the VM" opt-in that hands a guest a token scoped to its own VM.

The policy is a JSON file shared by every MCP server process, the CLI, the daemon
and the native app. It guards against agents acting where the user has not said
they may; it is not a sandbox against a host agent that can already run arbitrary
shell commands as the user (such an agent could edit this file). For agents inside
a VM the boundary is real: they only ever hold a token for their own VM.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import time
from typing import Any, Callable, Iterator, Literal

from pydantic import BaseModel, ConfigDict, Field

from .credentials import note_secret
from .paths import config_path, write_private

# Not a secret. Both sides are hashed with it so compare_digest always sees
# equal-length digests, including when the presented token is the wrong length.
_TOKEN_COMPARE_KEY = b"vmbridge-token-compare-v1"


# Things an agent can ask to do. Each maps to one gate below.
Capability = Literal[
    "screen",  # screenshots, OCR
    "input",  # keyboard and mouse
    "exec",  # run commands as the signed-in user
    "admin",  # run commands as root / SYSTEM / administrator
    "files",  # read, write and copy guest files
    "clipboard",
    "signin",  # type the stored password at the login screen
    "power",  # start, stop, suspend, resume, restart this VM
    "snapshot",  # list, take, revert snapshots of this VM
    "manage",  # create, clone, delete, reconfigure VMs; delete snapshots
]

IN_VM_CAPABILITIES = {"screen", "input", "exec", "admin", "files", "clipboard", "signin"}
SELF_MANAGE_CAPABILITIES = {"power", "snapshot"}


class AgentControlError(PermissionError):
    """An agent asked for something the user has not allowed."""


class PolicyFileError(RuntimeError):
    """The policy file exists but cannot be read or parsed."""


def _locked_down() -> "Policy":
    return Policy(agents_paused=True, default_agent_control=False)


class VmPolicy(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    agent_control: bool | None = None  # None: follow the global default
    paused: bool = False
    admin_exec: bool = True
    inside_agent: bool = False
    inside_self_manage: bool = False
    auto_checkpoint: bool = False
    confirm_destructive: bool = False  # ask a person before force stop or snapshot revert
    token: str | None = None  # bearer token for the agent inside this VM
    signin_user: str | None = None  # guest account whose password is stored for sign-in


class Policy(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: int = 1
    manage_all_vms: bool = False
    agents_paused: bool = False
    default_agent_control: bool = True
    show_menu_bar: bool = True
    notify_on_agent_start: bool = True
    daemon_port: int = 7865
    screenshot_max_width: int = 1280
    screenshot_max_height: int = 800
    auto_checkpoint_keep: int = 3
    vms: dict[str, VmPolicy] = Field(default_factory=dict)

    def vm(self, uuid: str) -> VmPolicy:
        return self.vms.get(_key(uuid)) or VmPolicy()

    def agent_control(self, uuid: str) -> bool:
        value = self.vm(uuid).agent_control
        return self.default_agent_control if value is None else value


@dataclass(frozen=True, slots=True)
class Scope:
    """Who is asking.

    ``mac``: an agent on the host (stdio MCP, or HTTP with the host token).
    ``inside``: an agent inside ``vm_uuid`` holding that VM's token.
    ``user``: the human, through the CLI or the native app (never gated).
    """

    kind: Literal["mac", "inside", "user"]
    vm_uuid: str | None = None
    client: str | None = None

    @property
    def label(self) -> str:
        if self.kind == "inside":
            return f"inside:{self.vm_uuid}"
        return self.kind


MAC = Scope("mac")
USER = Scope("user")

# Stands in for "a VM that does not exist yet" when checking vm_create.
NEW_VM = "00000000-0000-0000-0000-000000000000"


def _key(uuid: str) -> str:
    return uuid.strip().strip("{}").lower()


def new_token() -> str:
    token = "pmcp_" + secrets.token_urlsafe(32)
    note_secret(token)
    return token


def _token_digest(value: str) -> bytes:
    return hmac.new(_TOKEN_COMPARE_KEY, value.encode("utf-8", "surrogatepass"), hashlib.sha256).digest()


def tokens_match(given: str | None, expected: str | None) -> bool:
    """Constant-time token comparison that never raises.

    Header values can hold any byte. Both sides are hashed first so the compare
    always runs on equal-length digests: ``compare_digest`` returns as soon as
    the lengths differ, which would otherwise leak the secret's length.
    """

    if not given or not expected:
        return False
    return hmac.compare_digest(_token_digest(given), _token_digest(expected))


def _note_policy_tokens(policy: Policy) -> None:
    for entry in policy.vms.values():
        note_secret(entry.token)


class PolicyStore:
    """Read-mostly access to the shared policy file with cross-process locking."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._cache: tuple[float, int, Policy] | None = None

    @property
    def path(self) -> Path:
        return self._path or config_path()

    def load(self) -> Policy:
        """The current policy. Fails closed: an unreadable file means "agents paused"."""

        path = self.path
        try:
            stat = path.stat()
        except FileNotFoundError:
            return Policy()
        except OSError:
            return _locked_down()
        if self._cache and self._cache[0] == stat.st_mtime and self._cache[1] == stat.st_size:
            _note_policy_tokens(self._cache[2])
            return self._cache[2]
        last_error: Exception | None = None
        for _ in range(3):  # a writer may be mid-replace; transient errors (EMFILE) happen
            try:
                policy = Policy.model_validate_json(path.read_text(encoding="utf-8"))
                break
            except (OSError, ValueError) as exc:
                last_error = exc
                time.sleep(0.02)
        else:
            # Never widen access because of a half-written, corrupt or unreadable
            # file, and never cache that state: pause every agent until it is fixed.
            del last_error
            return _locked_down()
        self._cache = (stat.st_mtime, stat.st_size, policy)
        _note_policy_tokens(policy)
        return policy

    def _load_for_update(self) -> Policy:
        path = self.path
        if not path.exists():
            return Policy()
        try:
            return Policy.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PolicyFileError(
                f"{path} cannot be read ({exc}); agents stay paused until it is fixed or removed. "
                "Removing it restores the defaults."
            ) from exc

    @contextmanager
    def _locked(self) -> Iterator[None]:
        lock_path = self.path.with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def update(self, mutate: Callable[[Policy], Any]) -> Policy:
        with self._locked():
            self._cache = None
            # Never write defaults back over a file we could not parse: that would
            # erase pauses and inside-agent tokens.
            policy = self._load_for_update()
            mutate(policy)
            write_private(self.path, policy.model_dump_json(indent=2) + "\n")
            self._cache = None
            return policy

    def update_vm(self, uuid: str, name: str | None = None, **changes: Any) -> VmPolicy:
        key = _key(uuid)
        unknown = set(changes) - set(VmPolicy.model_fields)
        if unknown:
            raise ValueError("unknown VM policy fields: " + ", ".join(sorted(unknown)))

        def mutate(policy: Policy) -> None:
            entry = policy.vms.get(key, VmPolicy()).model_copy()
            for field, value in changes.items():
                setattr(entry, field, value)
            if name:
                entry.name = name
            if entry.inside_agent and not entry.token:
                entry.token = new_token()
            policy.vms[key] = entry

        return self.update(mutate).vms[key]

    def rotate_token(self, uuid: str) -> str:
        token = new_token()
        self.update_vm(uuid, token=token)
        return token

    def vm_for_token(self, token: str) -> str | None:
        if not token:
            return None
        # Compare every stored token. Returning on the first hit would make the
        # work depend on which VM matched.
        found: str | None = None
        for uuid, entry in self.load().vms.items():
            if not entry.token:
                continue
            if tokens_match(token, entry.token) and entry.inside_agent and found is None:
                found = uuid
        return found

    # -- enforcement --------------------------------------------------------------

    def check(
        self, scope: Scope, uuid: str, capability: Capability, *, vm_name: str | None = None, grant_manage: bool = False
    ) -> None:
        """Raise AgentControlError unless ``scope`` may use ``capability`` on ``uuid``.

        ``grant_manage``: the human approved this one call in the agent's prompt, which
        stands in for the global "manage all VMs" switch only; every other rule applies.
        """

        if scope.kind == "user":
            return
        policy = self.load()
        key = _key(uuid)
        label = repr(vm_name) if vm_name else key
        entry = policy.vm(key)

        if scope.kind == "inside":
            if _key(scope.vm_uuid or "") != key:
                raise AgentControlError(
                    "An agent inside a VM can only act on its own VM. "
                    f"This token belongs to {scope.vm_uuid}, not {label}."
                )
            if not entry.inside_agent:
                raise AgentControlError(
                    f"'Agent Inside the VM' is turned off for {label}. The user can turn it on in "
                    "VMBridge › VM › AI Agents, or run: "
                    f"vmbridge agent set {key} --inside-agent on"
                )

        if policy.agents_paused:
            raise AgentControlError(
                "The user has paused all agents. Wait for them to resume agent control "
                "(VMBridge › Resume Agents, or: vmbridge agent resume --all)."
            )
        if entry.paused:
            raise AgentControlError(
                f"The user has taken back control of {label} and paused agents on it. "
                f"Ask them to resume it (vmbridge agent resume {key})."
            )

        if capability == "manage":
            if scope.kind == "inside":
                raise AgentControlError("Agents inside a VM cannot create, delete or reconfigure VMs.")
            # "Manage all VMs" never overrides a VM the user explicitly put off-limits
            # (checked first: turning the global switch on would not help here).
            if key != NEW_VM and not policy.agent_control(key):
                raise AgentControlError(
                    f"Agent control is turned off for {label}, so agents may not clone, delete or reconfigure it "
                    f"either. Ask the user to allow it (vmbridge agent set {key} --control on)."
                )
            if not (policy.manage_all_vms or grant_manage):
                raise AgentControlError(
                    "Managing VMs (create, clone, delete, reconfigure, delete snapshots) needs the global "
                    "switch 'Let agents on this Mac manage all VMs'. Ask the user to turn it on in "
                    "VMBridge › Settings › AI Agents, or to run: vmbridge agent manage-all on"
                )
            return

        if not policy.agent_control(key):
            raise AgentControlError(
                f"Agent control is turned off for {label}. Ask the user to allow it in "
                f"VMBridge › VM › AI Agents, or to run: vmbridge agent set {key} --control on"
            )

        if capability == "admin" and not entry.admin_exec:
            raise AgentControlError(
                f"Administrator commands are turned off for {label} "
                f"(vmbridge agent set {key} --admin on)."
            )

        if scope.kind == "inside" and capability in SELF_MANAGE_CAPABILITIES and not entry.inside_self_manage:
            raise AgentControlError(
                f"The agent inside {label} may not snapshot, revert or restart its own VM. The user can allow "
                f"it with: vmbridge agent set {key} --inside-self-manage on"
            )

    def describe(self, uuid: str) -> dict[str, Any]:
        """Effective settings for one VM, for status output."""

        policy = self.load()
        entry = policy.vm(uuid)
        return {
            "agent_control": policy.agent_control(uuid),
            "paused": entry.paused or policy.agents_paused,
            "admin_exec": entry.admin_exec,
            "inside_agent": entry.inside_agent,
            "inside_self_manage": entry.inside_self_manage,
            "auto_checkpoint": entry.auto_checkpoint,
            "confirm_destructive": entry.confirm_destructive,
            "manage_all_vms": policy.manage_all_vms,
            "signin_user": entry.signin_user,
        }


def policy_json(policy: Policy, *, include_tokens: bool = False) -> dict[str, Any]:
    data = json.loads(policy.model_dump_json())
    if not include_tokens:
        for entry in data.get("vms", {}).values():
            entry["token"] = "set" if entry.get("token") else None
    return data
