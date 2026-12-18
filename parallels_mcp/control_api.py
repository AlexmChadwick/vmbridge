"""The native app's control API (docs/CONTROL_API.md), served by the daemon on 127.0.0.1.

The app is the user's own interface, so these endpoints act with ``source=user``
and are not subject to agent policy — except that they never reveal passwords.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import secrets
from .policy import Policy, VmPolicy, policy_json

POLICY_FIELDS = {
    "manage_all_vms",
    "agents_paused",
    "default_agent_control",
    "show_menu_bar",
    "notify_on_agent_start",
    "screenshot_max_width",
    "screenshot_max_height",
    "daemon_port",
}
VM_AGENT_FIELDS = {
    "agent_control",
    "paused",
    "admin_exec",
    "inside_agent",
    "inside_self_manage",
    "auto_checkpoint",
    "confirm_destructive",
}


def _services():
    from .services import get_services

    return get_services()


def _error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def _body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON body: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    return data


def _record(summary: str, *, vm_uuid: str | None = None, vm_name: str | None = None, ok: bool = True, error: str | None = None) -> None:
    _services().log.record(source="user", client="app", action="app", summary=summary, ok=ok, error=error, vm_uuid=vm_uuid, vm_name=vm_name)


async def _vm(request: Request) -> tuple[str, str]:
    services = _services()
    uuid = await services.vms.resolve(request.path_params["uuid"])
    name = next((v.name for v in await services.vms.list_vms() if v.uuid == uuid), uuid)
    return uuid, name


def _handler(func):
    async def wrapped(request: Request) -> Response:
        try:
            return await func(request)
        except (ValueError, KeyError) as exc:
            return _error(str(exc), 400)
        except Exception as exc:  # report, never crash the daemon
            from .policy import PolicyFileError
            from .vm import AmbiguousVmError, VmNotFoundError

            if isinstance(exc, VmNotFoundError):
                status = 404
            elif isinstance(exc, (AmbiguousVmError, PolicyFileError)):
                status = 409  # the request is fine; the state needs sorting out first
            else:
                status = 500
            return _error(str(exc), status)

    return wrapped


# -- status & policy ------------------------------------------------------------------


@_handler
async def status(request: Request) -> Response:
    from .cli import status_data
    from .daemon import read_info

    data = await status_data(close_native=False)
    info = read_info() or {}
    data["daemon"] = {k: info.get(k) for k in ("pid", "port", "started_at", "mcp_urls")}
    return JSONResponse(data)


@_handler
async def set_policy(request: Request) -> Response:
    body = await _body(request)
    unknown = set(body) - POLICY_FIELDS
    if unknown:
        raise ValueError("unknown policy fields: " + ", ".join(sorted(unknown)))
    # Store what the values mean ("false" -> False, "9000" -> 9000), never the raw input.
    validated = Policy.model_validate({**Policy().model_dump(), **body})
    changes = {key: getattr(validated, key) for key in body}
    if "daemon_port" in changes and not 1024 <= changes["daemon_port"] <= 65535:
        raise ValueError("daemon_port must be between 1024 and 65535")
    for key in ("screenshot_max_width", "screenshot_max_height"):
        if key in changes and not 200 <= changes[key] <= 4096:
            raise ValueError(f"{key} must be between 200 and 4096")

    def mutate(policy: Policy) -> None:
        for key, value in changes.items():
            setattr(policy, key, value)

    policy = _services().policy.update(mutate)
    _record("Settings: " + ", ".join(f"{k}={v}" for k, v in changes.items()))
    data = policy_json(policy)
    data.pop("vms", None)
    return JSONResponse(data)


@_handler
async def set_vm_agent(request: Request) -> Response:
    uuid, name = await _vm(request)
    body = await _body(request)
    unknown = set(body) - VM_AGENT_FIELDS
    if unknown:
        raise ValueError("unknown VM agent fields: " + ", ".join(sorted(unknown)))
    validated = VmPolicy.model_validate(body)
    changes = {key: getattr(validated, key) for key in body}
    store = _services().policy
    store.update_vm(uuid, name=name, **changes)
    _record(f"{name}: " + ", ".join(f"{k}={'on' if v else 'off'}" for k, v in changes.items()), vm_uuid=uuid, vm_name=name)
    described = store.describe(uuid)
    described["has_password"] = await secrets.has_password(uuid)
    return JSONResponse(described)


# -- power, screen, snapshots ---------------------------------------------------------


@_handler
async def power(request: Request) -> Response:
    uuid, name = await _vm(request)
    action = (await _body(request)).get("action")
    life = _services().lifecycle
    calls = {
        "start": life.ensure_running,
        "stop": life.stop,
        "kill": lambda u: life.stop(u, force=True),
        "suspend": life.suspend,
        "resume": life.resume,
        "restart": life.restart,
        "pause": life.pause,
    }
    if action not in calls:
        raise ValueError("action must be one of: " + ", ".join(calls))
    try:
        result = await calls[action](uuid)
    except Exception as exc:
        _record(f"{action} {name}", vm_uuid=uuid, vm_name=name, ok=False, error=str(exc))
        raise
    _record(f"{action.title()} {name}", vm_uuid=uuid, vm_name=name)
    if action in {"stop", "kill", "restart"}:
        try:
            await _services().native.call("forget", uuid=uuid)
        except Exception:
            pass
    return JSONResponse({"ok": True, "message": result.message})


@_handler
async def screen(request: Request) -> Response:
    uuid, _ = await _vm(request)
    services = _services()
    state = (await services.vms.status(uuid)).status.lower()
    if state != "running":
        return _error(f"VM is {state}", 409)
    max_width = max(160, min(int(request.query_params.get("max_width", 960)), 3840))
    fmt = request.query_params.get("format", "jpeg").lower()
    try:
        shot = await services.computer.screenshot(
            uuid, max_size=(max_width, max_width), image_format="jpeg" if fmt in {"jpg", "jpeg"} else "png", quality=70
        )
    except Exception as exc:
        return _error(str(exc), 409)
    return Response(shot.data, media_type=shot.mime_type, headers={"Cache-Control": "no-store"})


@_handler
async def snapshots(request: Request) -> Response:
    uuid, name = await _vm(request)
    service = _services().snapshots
    if request.method == "GET":
        return JSONResponse([s.model_dump() for s in await service.list(uuid)])
    body = await _body(request)
    snap_name = str(body.get("name") or "").strip()
    if not snap_name:
        raise ValueError("name is required")
    result = await service.create(uuid, snap_name, body.get("description"))
    _record(f"Snapshot {snap_name!r} of {name}", vm_uuid=uuid, vm_name=name)
    return JSONResponse({"ok": True, "message": result.message, "snapshot_id": result.snapshot_id})


@_handler
async def snapshot_item(request: Request) -> Response:
    from . import notes

    uuid, name = await _vm(request)
    service = _services().snapshots
    snap_id = request.path_params["snap"]
    if request.method == "DELETE":
        result = await service.delete(uuid, snap_id)
        _record(f"Deleted snapshot {snap_id} of {name}", vm_uuid=uuid, vm_name=name)
        return JSONResponse({"ok": True, "message": result.message})
    result = await service.revert(uuid, snap_id)
    notes.add_note(uuid, f"The user reverted this VM to snapshot {snap_id} from the app. Work done after it is gone.", author="user", kind="revert")
    _record(f"Reverted {name} to {snap_id}", vm_uuid=uuid, vm_name=name)
    try:
        await _services().native.call("forget", uuid=uuid)
    except Exception:
        pass
    return JSONResponse({"ok": True, "message": result.message})


# -- inside-VM agent ----------------------------------------------------------------


async def _inside_payload(uuid: str, name: str) -> dict[str, Any]:
    from .agents import inside_snippets
    from .daemon import inside_urls

    entry = _services().policy.load().vm(uuid)
    try:
        addresses = (await _services().vms.status(uuid)).ip_addresses
    except Exception:
        addresses = []
    urls = await asyncio.to_thread(inside_urls, None, addresses)  # runs prlsrvctl: keep it off the event loop
    token = entry.token if entry.inside_agent else None
    return {
        "enabled": entry.inside_agent,
        "token": token,
        "urls": urls,
        "snippets": inside_snippets(urls[0] if urls else None, token) if token else {},
    }


@_handler
async def inside(request: Request) -> Response:
    uuid, name = await _vm(request)
    return JSONResponse(await _inside_payload(uuid, name))


@_handler
async def inside_rotate(request: Request) -> Response:
    uuid, name = await _vm(request)
    entry = _services().policy.load().vm(uuid)
    if not entry.inside_agent:
        raise ValueError("Turn on 'Agent inside the VM' first.")
    _services().policy.rotate_token(uuid)
    _record(f"Rotated the inside-agent token for {name}", vm_uuid=uuid, vm_name=name)
    return JSONResponse(await _inside_payload(uuid, name))


@_handler
async def inside_setup(request: Request) -> Response:
    from .agents import connect_inside

    uuid, name = await _vm(request)
    agent = (await _body(request)).get("agent")
    if not agent:
        raise ValueError("agent is required")
    try:
        result = await connect_inside(str(agent), uuid)
    except (RuntimeError, OSError, ValueError) as exc:
        # e.g. the guest's config could not be read, so it was left alone: same shape as other failures.
        result = {"ok": False, "message": str(exc), "log": ""}
    _record(f"Set up {agent} inside {name}", vm_uuid=uuid, vm_name=name, ok=bool(result.get("ok")), error=None if result.get("ok") else result.get("message"))
    return JSONResponse(result, status_code=200 if result.get("ok") else 500)


# -- password -------------------------------------------------------------------------


@_handler
async def password(request: Request) -> Response:
    uuid, name = await _vm(request)
    store = _services().policy
    if request.method == "GET":
        stored = await secrets.get_password(uuid)
        return JSONResponse({"user": stored[0] if stored else store.load().vm(uuid).signin_user, "has_password": stored is not None})
    if request.method == "DELETE":
        await secrets.delete_password(uuid)
        store.update_vm(uuid, name=name, signin_user=None)
        _record(f"Removed the sign-in password for {name}", vm_uuid=uuid, vm_name=name)
        return JSONResponse({"user": None, "has_password": False})
    body = await _body(request)
    user, pw = str(body.get("user") or "").strip(), str(body.get("password") or "")
    if not user or not pw:
        raise ValueError("user and password are required")
    await secrets.set_password(uuid, user, pw)
    store.update_vm(uuid, name=name, signin_user=user)
    _record(f"Stored a sign-in password for {user} on {name}", vm_uuid=uuid, vm_name=name)
    return JSONResponse({"user": user, "has_password": True})


# -- activity, agents, doctor ------------------------------------------------------------


@_handler
async def activity(request: Request) -> Response:
    limit = max(1, min(int(request.query_params.get("limit", 200)), 2000))
    vm = request.query_params.get("vm")
    after = request.query_params.get("after")
    events = _services().log.read(limit=limit if not after else 2000, vm=vm)
    if after:
        # Inclusive: events can share a millisecond; the app de-duplicates repeats.
        events = [e for e in events if str(e.get("ts", "")) >= after][-limit:]
    return JSONResponse({"events": events})


@_handler
async def agents_list(request: Request) -> Response:
    from .agents import list_host_agents

    return JSONResponse(list_host_agents())


@_handler
async def agents_connect(request: Request) -> Response:
    from .agents import connect_host

    agent = request.path_params["agent"]
    remove = request.url.path.endswith("/disconnect")
    result = await connect_host(agent, remove=remove)
    _record(("Removed from " if remove else "Added to ") + agent, ok=bool(result.get("ok")), error=None if result.get("ok") else result.get("message"))
    return JSONResponse(result, status_code=200 if result.get("ok") else 500)


@_handler
async def doctor(request: Request) -> Response:
    from .doctor import run_doctor_report

    vm = request.query_params.get("vm")
    report = await run_doctor_report(guest=_services().guest, vm=vm) if vm else await run_doctor_report()
    return JSONResponse(report.model_dump())


def routes() -> list[Route]:
    return [
        Route("/api/status", status, methods=["GET"]),
        Route("/api/policy", set_policy, methods=["POST"]),
        Route("/api/vms/{uuid}/agent", set_vm_agent, methods=["POST"]),
        Route("/api/vms/{uuid}/power", power, methods=["POST"]),
        Route("/api/vms/{uuid}/screen", screen, methods=["GET"]),
        Route("/api/vms/{uuid}/snapshots", snapshots, methods=["GET", "POST"]),
        Route("/api/vms/{uuid}/snapshots/{snap}/revert", snapshot_item, methods=["POST"]),
        Route("/api/vms/{uuid}/snapshots/{snap}", snapshot_item, methods=["DELETE"]),
        Route("/api/vms/{uuid}/inside", inside, methods=["GET"]),
        Route("/api/vms/{uuid}/inside/rotate", inside_rotate, methods=["POST"]),
        Route("/api/vms/{uuid}/inside/setup", inside_setup, methods=["POST"]),
        Route("/api/vms/{uuid}/password", password, methods=["GET", "POST", "DELETE"]),
        Route("/api/activity", activity, methods=["GET"]),
        Route("/api/agents", agents_list, methods=["GET"]),
        Route("/api/agents/{agent}/connect", agents_connect, methods=["POST"]),
        Route("/api/agents/{agent}/disconnect", agents_connect, methods=["POST"]),
        Route("/api/doctor", doctor, methods=["GET"]),
    ]
