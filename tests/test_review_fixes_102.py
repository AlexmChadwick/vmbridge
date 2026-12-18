"""Fixes from the 1.0.2 code review: finish_install consent, Tools-disc detection,
vm_type_secret kind, and the orphan scan on stray file names."""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-review102-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import cleanup, secret_ops, secrets, server  # noqa: E402
from parallels_mcp.audit import ActivityLog  # noqa: E402
from parallels_mcp.paths import jobs_dir, notes_dir, state_dir  # noqa: E402

UUID = "44444444-4444-4444-4444-444444444444"
SECRET = "Rev1ewS3cret!pw"


class Ctx:
    session = None

    async def report_progress(self, *args, **kwargs) -> None:
        pass


class _Home(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="pmcp-test-review102-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        patch = mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": str(self.home), "PARALLELS_MCP_NO_ELICIT": "1"})
        patch.start()
        self.addCleanup(patch.stop)
        server.S.log = ActivityLog(self.home / "activity.jsonl")
        self.ctx = Ctx()
        scope = SimpleNamespace(kind="host", label="host", client="test")
        self.target = server.Target(uuid=UUID, name="T", scope=scope, client="test")


class FinishInstallConsentTests(_Home):
    async def test_consent_is_passed_to_the_gate(self) -> None:
        gate_target = mock.AsyncMock(return_value=self.target)
        with (
            mock.patch.object(server.S.gate, "target", gate_target),
            mock.patch("parallels_mcp.autoinstall.finish", mock.AsyncMock(return_value={"ok": True})),
        ):
            await server.vm_finish_install(self.ctx, consent="this_vm", vm=UUID)
        self.assertEqual(gate_target.await_args.kwargs.get("consent"), "this_vm")
        self.assertEqual(gate_target.await_args.args[2], "manage")


class ToolsDiscDetectionTests(unittest.TestCase):
    def status(self, **discs):
        return SimpleNamespace(optical_discs=discs)

    def test_only_parallels_tools_isos_count(self) -> None:
        f = server._tools_disc_images
        self.assertTrue(f(self.status(cdrom0={"image": "/Applications/Parallels Desktop.app/Contents/Resources/Tools/prl-tools-lin-arm.iso", "state": "connected"})))
        self.assertTrue(f(self.status(cdrom0={"image": "prl-tools-win.iso"})))
        for image in ("/Users/a/Downloads/vmware-tools.iso", "/x/build-tools.iso", "/x/ubuntu-24.04-tools-live.iso", "/x/prl-tools-lin.iso.bak", ""):
            self.assertFalse(f(self.status(cdrom0={"image": image, "state": "connected"})), image)

    def test_a_disconnected_tools_disc_does_not_count(self) -> None:
        self.assertFalse(server._tools_disc_images(self.status(cdrom0={"image": "prl-tools-lin.iso", "state": "disconnected"})))


class InstallToolsEffectTests(_Home):
    async def run_install(self, before: dict, after: dict) -> str:
        statuses = [
            SimpleNamespace(guest_tools_state="not_installed", guest_tools_version=None, optical_discs=before, architecture="arm64"),
            SimpleNamespace(guest_tools_state="not_installed", guest_tools_version=None, optical_discs=after, architecture="arm64"),
        ]
        ok = SimpleNamespace(ok=True, stdout="", stderr="", returncode=0)
        with (
            mock.patch.object(server.S.gate, "target", mock.AsyncMock(return_value=self.target)),
            mock.patch.object(server.S.vms, "status", mock.AsyncMock(side_effect=statuses)),
            mock.patch.object(server.S.vms, "os_family", mock.AsyncMock(return_value="linux")),
            mock.patch.object(server.S.guest, "tools_install_pending", return_value=False),
            mock.patch.object(server.S.guest, "note_tools_install"),
            mock.patch.object(server.S.guest, "clear_tools_install") as cleared,
            mock.patch.object(server.S.guest, "execute", mock.AsyncMock(side_effect=RuntimeError("no tools"))),
            mock.patch.object(server, "_install_boot_sample", mock.AsyncMock(return_value=(None, None))),
            mock.patch("parallels_mcp.prl.run_prlctl", mock.AsyncMock(return_value=ok)) as prlctl,
            mock.patch("parallels_mcp.discs.eject_guest", mock.AsyncMock()),
            mock.patch.object(server, "tools_iso_path", return_value=Path("/PD/prl-tools-lin-arm.iso")),
            mock.patch("asyncio.sleep", mock.AsyncMock()),
        ):
            result = await server.vm_install_tools(self.ctx, vm=UUID)
            self.prlctl_calls = [c.args for c in prlctl.await_args_list]
            self.cleared = cleared.called
        return result.content[0].text

    async def test_other_tools_named_disc_falls_back(self) -> None:
        text = await self.run_install({}, {"cdrom0": {"image": "/x/vmware-tools.iso", "state": "connected"}})
        self.assertIn("Mounted prl-tools-lin-arm.iso", text)
        self.assertTrue(any("--device-set" in c for c in self.prlctl_calls))
        self.assertTrue(self.cleared)

    async def test_a_tools_disc_that_was_already_there_falls_back(self) -> None:
        disc = {"cdrom0": {"image": "/PD/prl-tools-lin-arm.iso", "state": "connected"}}
        text = await self.run_install(disc, disc)
        self.assertIn("Mounted prl-tools-lin-arm.iso", text)

    async def test_a_newly_attached_tools_disc_counts(self) -> None:
        text = await self.run_install({}, {"cdrom0": {"image": "/PD/prl-tools-lin-arm.iso", "state": "connected"}})
        self.assertIn("installation started", text)
        self.assertFalse(any("--device-set" in c for c in self.prlctl_calls))


class TypeSecretKindTests(_Home):
    async def asyncSetUp(self) -> None:
        await secrets.set_password(UUID, "agent", SECRET)
        self.typed: list[str] = []

        async def type_keys(uuid, text, **kwargs):
            self.typed.append(text)
            return len(text)

        self.computer = SimpleNamespace(type_keys=type_keys)

    def vms(self, family: str):
        return SimpleNamespace(os_family=mock.AsyncMock(return_value=family))

    async def test_sudo_on_linux_types_the_stored_password(self) -> None:
        await secret_ops.type_secret(self.computer, UUID, kind="sudo", vms=self.vms("linux"))
        self.assertEqual(self.typed, [SECRET])

    async def test_sudo_on_windows_is_refused_without_typing(self) -> None:
        with self.assertRaisesRegex(ValueError, "only for Linux and macOS") as caught:
            await secret_ops.type_secret(self.computer, UUID, kind="sudo", vms=self.vms("windows"))
        self.assertEqual(self.typed, [])
        self.assertNotIn(SECRET, str(caught.exception))

    async def test_signin_on_windows_still_types(self) -> None:
        await secret_ops.type_secret(self.computer, UUID, kind="signin", vms=self.vms("windows"))
        self.assertEqual(self.typed, [SECRET])

    async def test_unknown_kind_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            await secret_ops.type_secret(self.computer, UUID, kind="root", vms=self.vms("linux"))
        self.assertEqual(self.typed, [])

    async def test_tool_passes_kind_through(self) -> None:
        with (
            mock.patch.object(server.S.gate, "target", mock.AsyncMock(return_value=self.target)),
            mock.patch.object(server, "_require_live_guest", mock.AsyncMock()),
            mock.patch.object(server.S.vms, "os_family", mock.AsyncMock(return_value="windows")),
            mock.patch.object(server.S, "computer", self.computer),
        ):
            with self.assertRaises(ValueError):
                await server.vm_type_secret(self.ctx, vm=UUID, kind="sudo")
            res = await server.vm_type_secret(self.ctx, vm=UUID, kind="signin")
        self.assertEqual(res["kind"], "signin")
        self.assertEqual(self.typed, [SECRET])


class OrphanScanTests(_Home):
    async def test_stray_file_names_are_skipped(self) -> None:
        notes_dir().mkdir(parents=True, exist_ok=True)
        jobs_dir().mkdir(parents=True, exist_ok=True)
        seeds = state_dir() / "install-seeds"
        seeds.mkdir(parents=True, exist_ok=True)
        (notes_dir() / f"{UUID}.jsonl").write_text("{}\n")
        (notes_dir() / "backup-old.jsonl").write_text("{}\n")
        (seeds / "README.json").write_text("{}")
        (jobs_dir() / "weird.json").write_text('{"uuid": "not-a-uuid"}')
        (jobs_dir() / "num.json").write_text('{"uuid": 12}')
        found = cleanup.stored_uuids()
        self.assertEqual(found, {UUID})

        vms = SimpleNamespace(list_vms=mock.AsyncMock(return_value=[]))
        missing = await cleanup.orphans(vms, clean=True)
        self.assertEqual(missing, [UUID])
        self.assertFalse((notes_dir() / f"{UUID}.jsonl").exists())
        self.assertTrue((notes_dir() / "backup-old.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
