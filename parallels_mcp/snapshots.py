"""Snapshot inspection and explicitly confirmed guest-state operations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, ConfigDict

from .prl import CommandResult, PrlCommandError, PrlOutputError, run_prlctl, run_prlctl_json
from .vm import VmService


Runner = Callable[..., Awaitable[CommandResult]]
JsonRunner = Callable[..., Awaitable[Any]]


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    date: str | None = None
    state: str | None = None
    current: bool = False
    parent_id: str | None = None


class SnapshotOperationResult(BaseModel):
    vm: str
    uuid: str
    action: str
    snapshot_id: str | None = None
    message: str


def _clean_id(value: Any) -> str:
    return str(value or "").strip().strip("{}").lower()


def _clean_message(text: str, fallback: str) -> str:
    cleaned = " ".join(str(text or "").replace("\r", " ").split())
    return cleaned or fallback


def _snapshot_rows(payload: Any) -> list[Snapshot]:
    if not isinstance(payload, dict):
        raise RuntimeError("Parallels returned an unexpected snapshot-list shape")
    rows: list[Snapshot] = []
    for raw_id, raw in payload.items():
        if not isinstance(raw, dict):
            continue
        rows.append(
            Snapshot(
                id=_clean_id(raw_id),
                name=str(raw.get("name", "")),
                date=raw.get("date"),
                state=raw.get("state"),
                current=bool(raw.get("current", False)),
                parent_id=_clean_id(raw.get("parent")) or None,
            )
        )
    return rows


class SnapshotService:
    def __init__(
        self,
        vms: VmService,
        json_runner: JsonRunner = run_prlctl_json,
        runner: Runner = run_prlctl,
    ) -> None:
        self._vms = vms
        self._json_runner = json_runner
        self._runner = runner

    async def list(self, vm: str) -> list[Snapshot]:
        uuid = await self._vms.resolve(vm)
        try:
            payload = await self._json_runner("snapshot-list", uuid, "-j", timeout=30.0)
        except PrlOutputError:
            # A VM without snapshots makes `snapshot-list -j` print nothing at all.
            return []
        return _snapshot_rows(payload)

    async def create(self, vm: str, name: str, description: str | None = None) -> SnapshotOperationResult:
        uuid = await self._vms.resolve(vm)
        args = ["snapshot", uuid, "--name", name]
        if description:
            args.extend(["--description", description])
        result = await self._runner(*args, timeout=300.0)
        if not result.ok:
            raise PrlCommandError(result)
        created = None
        try:
            created = next((item for item in await self.list(uuid) if item.name == name and item.current), None)
        except Exception:
            created = None
        return SnapshotOperationResult(
            vm=vm,
            uuid=uuid,
            action="snapshot_create",
            snapshot_id=created.id if created else None,
            message=_clean_message(result.stdout, "snapshot created"),
        )

    async def revert(self, vm: str, snapshot: str | None = None) -> SnapshotOperationResult:
        """Revert to a snapshot by name or id, or to the newest snapshot when omitted."""

        uuid = await self._vms.resolve(vm)
        snapshots = await self.list(vm)
        if snapshot is None or not str(snapshot).strip():
            if not snapshots:
                raise RuntimeError(f"VM {vm!r} has no snapshots to revert to")
            matches = [max(snapshots, key=lambda item: item.date or "")]
        else:
            requested_id = _clean_id(snapshot)
            matches = [item for item in snapshots if item.id == requested_id or item.name == snapshot]
        if len(matches) != 1:
            raise RuntimeError(f"Snapshot {snapshot!r} was not uniquely found for VM {vm!r}")
        snapshot_id = matches[0].id
        result = await self._runner("snapshot-switch", uuid, "--id", snapshot_id, timeout=600.0)
        if not result.ok:
            raise PrlCommandError(result)
        return SnapshotOperationResult(
            vm=vm,
            uuid=uuid,
            action="snapshot_revert",
            snapshot_id=snapshot_id,
            message=_clean_message(result.stdout, f"reverted to {matches[0].name!r}"),
        )

    async def delete(
        self,
        vm: str,
        snapshot: str,
        delete_children: bool = False,
    ) -> SnapshotOperationResult:
        uuid = await self._vms.resolve(vm)
        snapshots = await self.list(vm)
        requested_id = _clean_id(snapshot)
        matches = [item for item in snapshots if item.id == requested_id or item.name == snapshot]
        if len(matches) != 1:
            raise RuntimeError(f"Snapshot {snapshot!r} was not uniquely found for VM {vm!r}")
        snapshot_id = matches[0].id
        args = ["snapshot-delete", uuid, "--id", snapshot_id]
        if delete_children:
            args.append("-c")
        result = await self._runner(*args, timeout=600.0)
        if not result.ok:
            raise PrlCommandError(result)
        return SnapshotOperationResult(
            vm=vm,
            uuid=uuid,
            action="snapshot_delete",
            snapshot_id=snapshot_id,
            message=_clean_message(result.stdout, "snapshot deleted"),
        )
