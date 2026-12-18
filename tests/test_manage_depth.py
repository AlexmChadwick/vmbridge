"""Vm configure, port forwards, and management edge paths (not optimize_windows isolation)."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from parallels_mcp.manage import (
    VmManagementService,
    add_port_forward,
    configure_vm,
    list_port_forwards,
    move_vm_to_trash,
    remove_port_forward,
    tools_iso_path,
)
from parallels_mcp.prl import CommandResult, PrlCommandError
from parallels_mcp.vm import VmService

UUID = "11111111-1111-1111-1111-111111111111"


class FakeJsonRunner:
    def __init__(self, *, state: str = "stopped", network: dict | None = None) -> None:
        self.state = state
        self.network = network or {"enabled": "on", "profile": "wifi"}

    async def __call__(self, *args: str, timeout: float):
        if args == ("list", "-a", "-j"):
            return [{"uuid": UUID, "name": "Ubuntu", "status": self.state}]
        if args == ("list", "-i", "-j", UUID):
            # prlctl list -i -j uses the "Network conditioner" key; snake_case is ignored.
            return [
                {
                    "uuid": UUID,
                    "name": "Ubuntu",
                    "status": self.state,
                    "os": "ubuntu",
                    "Network conditioner": self.network,
                }
            ]
        raise AssertionError(args)


class FakeRunner:
    def __init__(self, returncode: int = 0) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.returncode = returncode

    async def __call__(self, *args: str, timeout: float, stdin: str | None = None) -> CommandResult:
        self.calls.append(args)
        return CommandResult(args=("prlctl", *args), returncode=self.returncode, stdout="ok", stderr="")


class ConfigureVmTests(unittest.IsolatedAsyncioTestCase):
    async def test_changing_cpus_on_a_running_vm_is_refused(self) -> None:
        with self.assertRaises(RuntimeError) as caught:
            await configure_vm(VmService(FakeJsonRunner(state="running")), "Ubuntu", cpus=4)
        self.assertIn("shut down", str(caught.exception).lower())

    async def test_invalid_network_and_clipboard_values_are_rejected(self) -> None:
        vms = VmService(FakeJsonRunner())
        for kwargs, needle in (
            ({"network": "vpn"}, "shared"),
            ({"shared_clipboard": "both"}, "host-to-guest"),
            ({"startup_view": "tile"}, "headless"),
            ({"autostart": "always"}, "open-window"),
            ({"cpus": 0}, "between 1 and 64"),
            ({"memory_mb": 128}, "at least 512"),
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError) as caught:
                    await configure_vm(vms, "Ubuntu", runner=FakeRunner(), **kwargs)  # type: ignore[arg-type]
                self.assertIn(needle, str(caught.exception).lower())

    async def test_isolate_on_appends_the_guest_exec_warning(self) -> None:
        runner = FakeRunner()
        result = await configure_vm(VmService(FakeJsonRunner()), "Ubuntu", runner=runner, isolate=True)
        self.assertIn("isolate=on", ",".join(result.changed))
        self.assertIn("refuse guest commands", result.message.lower())

    async def test_nothing_to_change_is_an_error(self) -> None:
        with self.assertRaises(ValueError) as caught:
            await configure_vm(VmService(FakeJsonRunner()), "Ubuntu", runner=FakeRunner())
        self.assertIn("nothing to change", str(caught.exception).lower())

    async def test_stopped_vm_accepts_cpu_and_description_changes(self) -> None:
        runner = FakeRunner()
        result = await configure_vm(
            VmService(FakeJsonRunner()),
            "Ubuntu",
            runner=runner,
            cpus=2,
            description="",
        )
        self.assertIn("cpus=2", ",".join(result.changed))
        self.assertIn("description", result.changed)
        joined = " ".join(" ".join(call) for call in runner.calls)
        self.assertIn("--description", joined)

    async def test_network_and_clipboard_modes_apply_when_valid(self) -> None:
        runner = FakeRunner()
        result = await configure_vm(
            VmService(FakeJsonRunner()),
            "Ubuntu",
            runner=runner,
            network="bridged",
            shared_clipboard="guest-to-host",
            startup_view="window",
            autostart="open-window",
        )
        self.assertIn("network=bridged", ",".join(result.changed))
        self.assertIn("shared_clipboard=guest-to-host", ",".join(result.changed))


class PortForwardTests(unittest.IsolatedAsyncioTestCase):
    async def test_list_parses_tcp_and_udp_rules(self) -> None:
        payload = {
            "NAT server": {
                "TCP rules": {
                    "web": {"source port": "8080", "destination port": "80", "destination IP/VM id": "{" + UUID + "}"},
                },
                "UDP rules": {
                    "dns": {"source port": "5353", "destination port": "53", "destination IP/VM id": "{" + UUID + "}"},
                },
            }
        }

        async def runner(*args: str, timeout: float) -> CommandResult:
            return CommandResult(args=("prlsrvctl", *args), returncode=0, stdout=json.dumps(payload), stderr="")

        rules = await list_port_forwards(runner)
        self.assertEqual(rules[0].name, "web")
        self.assertEqual(rules[1].protocol, "udp")

    async def test_add_rejects_bad_protocol_and_ports(self) -> None:
        vms = VmService(FakeJsonRunner())
        with self.assertRaises(ValueError) as caught:
            await add_port_forward(vms, "Ubuntu", 8080, 80, protocol="sctp")
        self.assertIn("tcp", str(caught.exception).lower())
        with self.assertRaises(ValueError) as caught:
            await add_port_forward(vms, "Ubuntu", 0, 80)
        self.assertIn("between 1", str(caught.exception).lower())
        with self.assertRaises(ValueError) as caught:
            await add_port_forward(vms, "Ubuntu", 8080, 70000)
        self.assertIn("between 1", str(caught.exception).lower())

    async def test_add_port_forward_builds_a_rule_name(self) -> None:
        vms = VmService(FakeJsonRunner())

        async def run_argv(*args: str, timeout: float) -> CommandResult:
            return CommandResult(args=args, returncode=0, stdout="", stderr="")

        with mock.patch("parallels_mcp.prl.run_argv", run_argv):
            rule = await add_port_forward(vms, "Ubuntu", 8080, 80, name="my-rule")
        self.assertEqual(rule.name, "my-rule")
        self.assertEqual(rule.host_port, 8080)

    async def test_remove_raises_when_prlsrvctl_fails(self) -> None:
        async def runner(*args: str, timeout: float) -> CommandResult:
            return CommandResult(args=("prlsrvctl", *args), returncode=1, stdout="", stderr="nope")

        with mock.patch("parallels_mcp.prl.run_argv", runner):
            with self.assertRaises(PrlCommandError):
                await remove_port_forward("rule")


class MoveVmToTrashTests(unittest.IsolatedAsyncioTestCase):
    async def test_stopped_vm_bundle_moves_to_trash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "Ubuntu.pvm"
            bundle.mkdir()
            (bundle / "config.pvs").write_text("{}", encoding="utf-8")
            trash = Path(tmp) / "Trash"
            trash.mkdir()

            class Status:
                status = "stopped"
                home_path = str(bundle / "config.pvs")
                name = "Ubuntu"

            class Vms:
                async def resolve(self, _vm: str) -> str:
                    return UUID

                async def status(self, _uuid: str):
                    return Status()

            async def runner(*args: str, timeout: float, stdin: str | None = None) -> CommandResult:
                return CommandResult(args=("prlctl", *args), returncode=0, stdout="", stderr="")

            with (
                mock.patch("parallels_mcp.manage.Path.home", return_value=Path(tmp)),
                mock.patch("parallels_mcp.cleanup.purge", mock.AsyncMock()),
            ):
                result = await move_vm_to_trash(Vms(), "Ubuntu", runner=runner)  # type: ignore[arg-type]
        self.assertTrue(result.deleted)
        self.assertIn("Trash", result.message)


class ManagementServiceTests(unittest.TestCase):
    def test_reading_network_condition_does_not_change_it(self) -> None:
        runner = FakeRunner()
        service = VmManagementService(
            VmService(FakeJsonRunner(network={"enabled": "off", "profile": "edge"})),
            runner,
        )
        result = asyncio.run(service.set_network_condition("Ubuntu"))
        self.assertFalse(result.enabled)
        self.assertEqual(result.profile, "edge")
        self.assertEqual(result.message, "Current network condition: edge.")
        self.assertFalse(any(call and call[0] == "set" for call in runner.calls))

    def test_delete_surfaces_prlctl_failure(self) -> None:
        service = VmManagementService(VmService(FakeJsonRunner()), FakeRunner(returncode=1))
        with self.assertRaises(PrlCommandError):
            asyncio.run(service.delete("Ubuntu", confirm=True))

    def test_tools_iso_path_prefers_the_prlctl_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tools = Path(tmp) / "Resources" / "Tools"
            tools.mkdir(parents=True)
            iso = tools / "prl-tools-lin.iso"
            iso.write_bytes(b"x")
            prl = Path(tmp) / "MacOS" / "prlctl"
            prl.parent.mkdir(parents=True)
            prl.write_text("#!/bin/sh\n", encoding="utf-8")
            with mock.patch("shutil.which", return_value=str(prl)):
                found = tools_iso_path("linux", arm=False)
        self.assertIsNotNone(found)
        self.assertTrue(found.resolve() == iso.resolve(), f"{found!s} vs {iso!s}")
