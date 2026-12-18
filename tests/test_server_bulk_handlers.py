"""Exercise many MCP handlers with mocked services for coverage."""

from __future__ import annotations

import contextlib
import os
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("PARALLELS_MCP_NO_ELICIT", "1")

import parallels_mcp.services as services  # noqa: E402
from tests.prl_guard import patch_services_module  # noqa: E402

patch_services_module(services)

from parallels_mcp import server  # noqa: E402
from parallels_mcp.computer import Geometry, Shot  # noqa: E402
from parallels_mcp.gate import Target  # noqa: E402
from parallels_mcp.lifecycle import VmOperationResult  # noqa: E402
from parallels_mcp.manage import ConfigureResult, HeadlessResult, NetworkConditionResult, PortForward  # noqa: E402
from parallels_mcp.policy import MAC  # noqa: E402

MAC_SCOPE = MAC
from parallels_mcp.jobs import JobInfo, JobStatus  # noqa: E402
from parallels_mcp.snapshots import SnapshotOperationResult  # noqa: E402
from parallels_mcp.transfer import FileTransferResult  # noqa: E402
from parallels_mcp.vm import VmStatus  # noqa: E402


@contextlib.asynccontextmanager
async def _noop_heartbeat(*_args, **_kwargs):
    yield

UUID = "11111111-1111-1111-1111-111111111111"
CTX = object()


def target() -> Target:
    return Target(uuid=UUID, name="Ubuntu", scope=MAC, client="test")  # type: ignore[arg-type]


class Gate:
    policy = SimpleNamespace(load=mock.Mock(return_value=SimpleNamespace(manage_all_vms=True)))

    @contextlib.asynccontextmanager
    async def audit(self, *_args, **_kwargs):
        yield SimpleNamespace(note=lambda *_a, **_k: None, ok=True, error=None)

    async def target(self, *_args, **_kwargs):
        return target()

    async def reply(self, *_args, **_kwargs):
        return SimpleNamespace(is_error=False)

    async def checkpoint_before_destructive(self, *_args, **_kwargs) -> None:
        return None

    def record_denied(self, *_args, **_kwargs) -> None:
        return None

    async def vm_for_log(self, *_args, **_kwargs) -> str:
        return UUID

    def scope(self, _ctx: object):
        return MAC_SCOPE

    def max_size(self):
        return (1280, 720)


class BulkHandlerTests(unittest.IsolatedAsyncioTestCase):
    def services(self) -> SimpleNamespace:
        geometry = Geometry.fit(1280, 720, 1920, 1080)
        shot = Shot(b"png", "image/png", geometry, None, (1920, 1080), 0.0)
        status = VmStatus(uuid=UUID, name="Ubuntu", status="running", os_family="linux", guest_tools_state="installed")
        return SimpleNamespace(
            gate=Gate(),
            vms=SimpleNamespace(
                status=mock.AsyncMock(return_value=status),
                inventory=mock.AsyncMock(return_value=[]),
                resolve=mock.AsyncMock(return_value=UUID),
            ),
            computer=SimpleNamespace(
                steady_screenshot=mock.AsyncMock(return_value=shot),
                geometry=mock.AsyncMock(return_value=geometry),
                display_info=mock.AsyncMock(return_value={"width": 1920, "height": 1080}),
                cursor=mock.Mock(return_value=(10, 10)),
                forget=mock.Mock(),
                move=mock.AsyncMock(),
                button=mock.AsyncMock(),
                scroll=mock.AsyncMock(),
                press=mock.AsyncMock(),
                click=mock.AsyncMock(),
                drag=mock.AsyncMock(),
                wait_until_settled=mock.AsyncMock(return_value=True),
                wait_for_complete_frame=mock.AsyncMock(return_value=0.0),
                note_capture=mock.Mock(),
                remember_grid=mock.Mock(),
                frame_stats=mock.AsyncMock(return_value=(0.1, True)),
            ),
            guest=SimpleNamespace(
                tools_install_pending=mock.Mock(return_value=False),
                clear_tools_install=mock.Mock(),
                session=mock.AsyncMock(return_value=None),
                run_shell=mock.AsyncMock(return_value=SimpleNamespace(ok=True, stdout="")),
                execute=mock.AsyncMock(return_value=SimpleNamespace(ok=True, stdout="")),
            ),
            lifecycle=SimpleNamespace(
                wait_ready=mock.AsyncMock(return_value=VmOperationResult(vm="Ubuntu", uuid=UUID, action="wait_ready", message="ready", ok=True)),
                ensure_running=mock.AsyncMock(return_value=VmOperationResult(vm="Ubuntu", uuid=UUID, action="start", message="started", ok=True)),
                stop=mock.AsyncMock(return_value=VmOperationResult(vm="Ubuntu", uuid=UUID, action="stop", message="stopped", ok=True)),
                restart=mock.AsyncMock(return_value=VmOperationResult(vm="Ubuntu", uuid=UUID, action="restart", message="restarted", ok=True)),
                resume=mock.AsyncMock(return_value=VmOperationResult(vm="Ubuntu", uuid=UUID, action="resume", message="resumed", ok=True)),
                pause=mock.AsyncMock(return_value=VmOperationResult(vm="Ubuntu", uuid=UUID, action="pause", message="paused", ok=True)),
                suspend=mock.AsyncMock(return_value=VmOperationResult(vm="Ubuntu", uuid=UUID, action="suspend", message="suspended", ok=True)),
            ),
            manage=SimpleNamespace(
                set_headless=mock.AsyncMock(return_value=HeadlessResult(vm="Ubuntu", uuid=UUID, headless=True, message="ok")),
                set_network_condition=mock.AsyncMock(return_value=NetworkConditionResult(vm="Ubuntu", uuid=UUID, enabled=False, profile="off", message="ok")),
                clone=mock.AsyncMock(return_value=SimpleNamespace(source_vm="Ubuntu", source_uuid=UUID, name="Copy", linked=True, message="ok")),
            ),
            snapshots=SimpleNamespace(
                list=mock.AsyncMock(return_value=[]),
                create=mock.AsyncMock(
                    return_value=SnapshotOperationResult(
                        vm="Ubuntu", uuid=UUID, action="snapshot_create", snapshot_id="s", message="ok"
                    )
                ),
            ),
            sharing=SimpleNamespace(
                share_folder=mock.AsyncMock(return_value=SimpleNamespace(message="shared")),
                unshare_folder=mock.AsyncMock(return_value=SimpleNamespace(message="unshared")),
            ),
            transfer=SimpleNamespace(
                copy_from_guest=mock.AsyncMock(
                    return_value=FileTransferResult(
                        vm="Ubuntu",
                        uuid=UUID,
                        source="/tmp/a",
                        destination="/tmp/b",
                        bytes=1,
                        message="ok",
                        complete=True,
                    )
                ),
                copy_to_guest=mock.AsyncMock(
                    return_value=FileTransferResult(
                        vm="Ubuntu",
                        uuid=UUID,
                        source="/tmp/b",
                        destination="/tmp/a",
                        bytes=1,
                        message="ok",
                        complete=True,
                    )
                ),
                peek=mock.Mock(return_value=SimpleNamespace(uuid=UUID)),
            ),
            clipboard=SimpleNamespace(get=mock.AsyncMock(return_value="text"), set=mock.AsyncMock(return_value="pbcopy")),
            desktop=SimpleNamespace(),
            jobs=SimpleNamespace(
                list=mock.Mock(return_value=[]),
                summarize=mock.AsyncMock(return_value={"jobs": []}),
                run_bounded=mock.AsyncMock(return_value={"ok": True, "stdout": "", "stderr": "", "returncode": 0}),
                start=mock.AsyncMock(),
                status=mock.AsyncMock(
                    return_value=JobStatus(
                        id="j1",
                        vm="Ubuntu",
                        command="echo",
                        state="exited",
                        exit_code=0,
                        output="",
                        output_offset=0,
                        next_offset=0,
                        output_size=0,
                        more=False,
                    )
                ),
                get=mock.Mock(
                    return_value=JobInfo(
                        id="j1",
                        vm="Ubuntu",
                        uuid=UUID,
                        command="echo",
                        started_at="2020-01-01T00:00:00Z",
                        guest_dir="/tmp/jobs",
                    )
                ),
                stop=mock.AsyncMock(return_value={"job_id": "j1", "stopped": True}),
            ),
            log=SimpleNamespace(read=mock.Mock(return_value=[])),
            native=SimpleNamespace(call=mock.AsyncMock()),
            policy=SimpleNamespace(
                describe=mock.Mock(return_value={"admin_exec": True}),
                load=mock.Mock(return_value=SimpleNamespace(manage_all_vms=True)),
            ),
        )

    async def test_read_screen_find_text_cursor_and_log(self) -> None:
        svc = self.services()
        with mock.patch.object(server, "S", svc), mock.patch.object(server, "_ocr", mock.AsyncMock(return_value=(Geometry.fit(10, 10, 100, 100), []))), mock.patch.object(
            server, "_geometry", mock.AsyncMock(return_value=Geometry.fit(1280, 720, 1920, 1080))
        ):
            screen = await server.vm_read_screen(CTX)
            self.assertIn("lines", screen)
            found = await server.vm_find_text(CTX, text="Save")
            self.assertIn("matches", found)
            cursor = await server.vm_cursor(CTX)
            self.assertTrue(cursor["known"])
            log = await server.vm_log(CTX)
            self.assertEqual(log["vm"], "Ubuntu")

    async def test_power_and_wait_tools(self) -> None:
        svc = self.services()
        with mock.patch.object(server, "S", svc), mock.patch.object(server, "heartbeat", _noop_heartbeat):
            ready = await server.vm_wait_ready(CTX, timeout_s=5)
            self.assertEqual(ready.action, "wait_ready")
            started = await server.vm_start(CTX, wait=True, timeout_s=5)
            self.assertIn("ready", started.message.lower())
            stopped = await server.vm_stop(CTX)
            self.assertEqual(stopped.action, "stop")

    async def test_manage_and_snapshot_wrappers(self) -> None:
        svc = self.services()
        consent = object()
        configure = mock.AsyncMock(return_value=ConfigureResult(vm="Ubuntu", uuid=UUID, changed=["cpus=2"], message="ok"))
        with mock.patch.object(server, "S", svc), mock.patch("parallels_mcp.server.configure_vm", configure):
            configured = await server.vm_configure(CTX, consent=consent, cpus=2)
            self.assertEqual(configured.changed, ["cpus=2"])
        configure.assert_awaited()
        self.assertEqual(configure.await_args.kwargs.get("cpus"), 2)
        with mock.patch.object(server, "S", svc):
            headless = await server.vm_set_headless(CTX, consent=consent, enabled=True)
            self.assertTrue(headless.headless)
            self.assertEqual(svc.manage.set_headless.await_args.kwargs.get("enabled"), True)
            net = await server.vm_set_network_condition(CTX, consent=consent, profile="wifi")
            self.assertEqual(net.vm, "Ubuntu")
            self.assertEqual(svc.manage.set_network_condition.await_args.kwargs.get("profile"), "wifi")
            snaps = await server.snapshot_list(CTX)
            self.assertEqual(snaps, [])
            svc.snapshots.list.assert_awaited_once_with(UUID)
            created = await server.snapshot_create(CTX, name="base", confirm=True)
            self.assertEqual(created.action, "snapshot_create")
            self.assertEqual(svc.snapshots.create.await_args.args[1], "base")

    async def test_clipboard_and_desktop_wrappers(self) -> None:
        svc = self.services()
        open_target = mock.AsyncMock(return_value={"opened": "Safari", "kind": "app"})
        find_files = mock.AsyncMock(return_value={"paths": ["/home/dev/x"]})
        with (
            mock.patch.object(server, "S", svc),
            mock.patch.object(server, "open_target", open_target),
            mock.patch.object(server, "find_guest_files", find_files),
            mock.patch.object(server, "guest_windows", mock.AsyncMock(return_value={"windows": []})),
        ):
            clip = await server.vm_clipboard(CTX, text="hello")
            self.assertEqual(clip, {"set": True, "method": "pbcopy"})
            svc.clipboard.set.assert_awaited_once()
            self.assertEqual(svc.clipboard.set.await_args.args[1], "hello")
            opened = await server.vm_open(CTX, target="Safari")
            self.assertEqual(opened["opened"], "Safari")
            self.assertEqual(open_target.await_args.args[2], "Safari")
            found = await server.vm_find_files(CTX, name="notes")
            self.assertEqual(found["paths"], ["/home/dev/x"])
            self.assertEqual(find_files.await_args.args[2], "notes")
            listed = await server.vm_windows(CTX)
            self.assertIn("windows", listed)

    async def test_more_power_transfer_and_jobs(self) -> None:
        svc = self.services()
        svc.lifecycle.pause = mock.AsyncMock(
            return_value=VmOperationResult(vm="Ubuntu", uuid=UUID, action="pause", message="paused", ok=True)
        )
        svc.lifecycle.restart = mock.AsyncMock(
            return_value=VmOperationResult(vm="Ubuntu", uuid=UUID, action="restart", message="restarted", ok=True)
        )
        with (
            mock.patch.object(server, "S", svc),
            mock.patch.object(server, "heartbeat", _noop_heartbeat),
            mock.patch.object(server, "guest_windows", mock.AsyncMock(return_value={"windows": []})),
        ):
            paused = await server.vm_pause(CTX)
            self.assertEqual(paused.action, "pause")
            restarted = await server.vm_restart(CTX)
            self.assertEqual(restarted.action, "restart")
            jobs_page = await server.vm_job_list(CTX)
            self.assertIn("jobs", jobs_page)
            status = await server.vm_job_status(CTX, job_id="j1")
            self.assertEqual(status.state, "exited")
            copied = await server.vm_copy_from_guest(CTX, guest_path="/tmp/a", host_path="/tmp/b")
            self.assertTrue(copied.complete)
            status = await server.vm_status(CTX)
            self.assertEqual(status.name, "Ubuntu")
            shared = await server.vm_share_folder(CTX, name="share", host_path="/tmp/share", consent=object())
            self.assertIn("shared", shared.message)
            stopped = await server.vm_job_stop(CTX, job_id="j1")
            self.assertEqual(stopped["job_id"], "j1")
            unshared = await server.vm_unshare_folder(CTX, name="share", consent=object())
            self.assertIn("unshared", unshared.message)
            svc.snapshots.delete = mock.AsyncMock(
                return_value=SnapshotOperationResult(
                    vm="Ubuntu", uuid=UUID, action="snapshot_delete", snapshot_id="s", message="deleted"
                )
            )
            consent = object()
            deleted = await server.snapshot_delete(CTX, snapshot="base", confirm=True, consent=consent)
            self.assertEqual(deleted.action, "snapshot_delete")
            mine = PortForward(name="web", protocol="tcp", host_port=8080, vm_port=80, destination=UUID)
            other = PortForward(name="other", protocol="tcp", host_port=9090, vm_port=90, destination="deadbeef")
            with mock.patch("parallels_mcp.server.list_port_forwards", mock.AsyncMock(return_value=[mine, other])):
                forwards = await server.vm_port_forward(CTX, action="list", consent=consent)
            self.assertEqual(forwards, [mine])
            from parallels_mcp.doctor import DoctorReport

            with mock.patch(
                "parallels_mcp.server.run_doctor_report",
                mock.AsyncMock(return_value=DoctorReport(all_ok=True, host_checks=[], guest_checks=[])),
            ):
                report = await server.vm_doctor(CTX)
            self.assertTrue(report.all_ok)
            changelog = mock.Mock(wraps=server._changelog)
            with mock.patch.object(server, "_changelog", changelog):
                notes = await server.vm_changelog(latest_only=True)
            changelog.assert_called_once_with(True)
            self.assertTrue(notes)
            self.assertNotEqual(notes, "notes")

    async def test_input_send_keys_and_click_text(self) -> None:
        svc = self.services()
        geometry = Geometry.fit(100, 100, 1920, 1080)
        with (
            mock.patch.object(server, "S", svc),
            mock.patch.object(server, "_require_live_guest", mock.AsyncMock()),
            mock.patch.object(server, "_geometry", mock.AsyncMock(return_value=geometry)),
            mock.patch.object(
                server,
                "_locate_for_click",
                mock.AsyncMock(return_value=(geometry, [{"text": "OK", "center": (0.5, 0.5)}])),
            ),
            mock.patch.object(server, "_type", mock.AsyncMock(return_value="keys")),
        ):
            svc.gate.reply = mock.AsyncMock(return_value=SimpleNamespace(is_error=False))  # type: ignore[method-assign]
            await server.vm_click_text(CTX, text="OK", screenshot=False)
            await server.vm_send_keys(CTX, keys=["Return"])
            await server.vm_type(CTX, text="hi", screenshot=False)
        svc.computer.click.assert_awaited()
