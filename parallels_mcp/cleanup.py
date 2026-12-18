"""Remove VMBridge records without requiring a VM to remain registered."""
from __future__ import annotations

import json
from uuid import UUID

from . import secrets
from .paths import jobs_dir, notes_dir, state_dir
from .policy import PolicyStore


def orphan_uuid(value: str) -> str:
    try:
        return str(UUID(value.strip().strip("{}")))
    except ValueError:
        raise ValueError("Use a full VM UUID to access records for a deleted VM.") from None


async def purge(uuid: str, *, policy: PolicyStore | None = None) -> None:
    uuid = orphan_uuid(uuid)
    store = policy or PolicyStore()
    store.update(lambda p: p.vms.pop(uuid, None))
    await secrets.delete_password(uuid)
    (notes_dir() / f"{uuid}.jsonl").unlink(missing_ok=True)
    for path in jobs_dir().glob("*.json"):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if str(data.get("uuid", "")).strip("{}").lower() == uuid:
            path.unlink(missing_ok=True)
    # Seed files and manifests contain hashes only, but belong to this VM too.
    from .autoinstall import discard_seed
    discard_seed(uuid)


def stored_uuids(policy: PolicyStore | None = None) -> set[str]:
    stored = set((policy or PolicyStore()).load().vms) | set(secrets._load())
    stored.update(p.stem for p in notes_dir().glob("*.jsonl"))
    for path in jobs_dir().glob("*.json"):
        try:
            stored.add(json.loads(path.read_text())["uuid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    seed_dir = state_dir() / "install-seeds"
    stored.update(p.stem for p in seed_dir.glob("*.json"))
    found: set[str] = set()
    for value in stored:
        # Stray files (a notes backup, a hand-made seed) are not VM records. Skip
        # them instead of failing the whole scan, so doctor --clean-orphans works.
        try:
            found.add(orphan_uuid(str(value)))
        except (ValueError, AttributeError):
            continue
    return found


async def orphans(vms, *, clean: bool = False, policy: PolicyStore | None = None) -> list[str]:
    # A failed inventory must never look like an empty registry and purge everything.
    live = {v.uuid.strip("{}").lower() for v in await vms.list_vms()}
    missing = sorted(stored_uuids(policy) - live)
    if clean:
        for uuid in missing:
            await purge(uuid, policy=policy)
    return missing
