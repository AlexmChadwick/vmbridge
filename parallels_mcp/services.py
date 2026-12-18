"""One shared set of service objects per process (MCP server, daemon, CLI)."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property

from .audit import ActivityLog
from .clipboard import ClipboardService
from .computer import ComputerService
from .config import Settings
from .files import GuestFileService
from .gate import Gate
from .guest import GuestService
from .jobs import JobService
from .lifecycle import VmLifecycle
from .manage import VmManagementService
from .native import NativeClient
from .policy import PolicyStore
from .sharing import SharingService
from .signin import SignInService
from .snapshots import SnapshotService
from .transfer import FileTransferService
from .vm import VmService


def new_vm_service() -> VmService:
    """Build the shared VM inventory client. Tests may replace this."""

    return VmService()


@dataclass
class Services:
    settings: Settings

    @cached_property
    def vms(self) -> VmService:
        return new_vm_service()

    @cached_property
    def guest(self) -> GuestService:
        return GuestService(self.vms, activity=self.log)

    @cached_property
    def lifecycle(self) -> VmLifecycle:
        return VmLifecycle(self.vms, self.guest)

    @cached_property
    def native(self) -> NativeClient:
        return NativeClient()

    @cached_property
    def computer(self) -> ComputerService:
        return ComputerService(self.native)

    @cached_property
    def files(self) -> GuestFileService:
        return GuestFileService(self.guest)

    @cached_property
    def jobs(self) -> JobService:
        return JobService(self.guest, self.files)

    @cached_property
    def clipboard(self) -> ClipboardService:
        return ClipboardService(self.guest)

    @cached_property
    def snapshots(self) -> SnapshotService:
        return SnapshotService(self.vms)

    @cached_property
    def sharing(self) -> SharingService:
        return SharingService(self.vms)

    @cached_property
    def transfer(self) -> FileTransferService:
        return FileTransferService(self.vms, self.guest)

    @cached_property
    def manage(self) -> VmManagementService:
        return VmManagementService(self.vms)

    @cached_property
    def signin(self) -> SignInService:
        return SignInService(self.computer, self.guest)

    @cached_property
    def policy(self) -> PolicyStore:
        return PolicyStore()

    @cached_property
    def log(self) -> ActivityLog:
        return ActivityLog()

    @cached_property
    def gate(self) -> Gate:
        return Gate(
            vms=self.vms,
            policy=self.policy,
            log=self.log,
            computer=self.computer,
            snapshots=self.snapshots,
            default_vm=self.settings.default_vm,
        )


_services: Services | None = None


def get_services() -> Services:
    global _services
    if _services is None:
        _services = Services(Settings.from_env())
    return _services
