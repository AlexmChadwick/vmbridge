"""The unit suite refuses prlctl and prlsrvctl."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.prl_guard import (
    RefusingVmService,
    audit_hook,
    patch_services_module,
    spawned_name,
)


class SpawnNameTests(unittest.TestCase):
    def test_parallels_executables_are_recognized(self) -> None:
        self.assertEqual(spawned_name("subprocess.Popen", ("prlctl", ["prlctl", "list", "-a", "-j"], None, None)), "prlctl")
        self.assertEqual(
            spawned_name("os.exec", ("/usr/local/bin/prlsrvctl", ["prlsrvctl", "info"], None)),
            "prlsrvctl",
        )
        self.assertEqual(
            spawned_name("os.posix_spawn", ("/usr/local/bin/prlctl", ["prlctl", "list"], None)),
            "prlctl",
        )
        self.assertEqual(spawned_name("os.spawn", (os.P_WAIT, "prlsrvctl", ["prlsrvctl", "info"], None)), "prlsrvctl")

    def test_a_shell_whose_argument_mentions_prlctl_is_not_the_parallels_binary(self) -> None:
        stub = "/tmp/vmb-prl-guard/prlctl"
        self.assertIsNone(spawned_name("subprocess.Popen", ("/bin/sh", ["/bin/sh", stub, "list"], None, None)))
        self.assertIsNone(spawned_name("subprocess.Popen", ("/bin/bash", ["bash", "-c", "echo prlctl"], None, None)))


class AuditHookTests(unittest.TestCase):
    def test_a_prlctl_spawn_is_recorded_and_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "audit.log"
            with mock.patch.dict(os.environ, {"VMB_PRL_AUDIT_LOG": str(log)}):
                with self.assertRaises(RuntimeError) as caught:
                    audit_hook("subprocess.Popen", (None, ["prlctl", "list", "-a", "-j"], None, None))
            self.assertIn("prlctl", str(caught.exception))
            self.assertIn("subprocess.Popen", str(caught.exception))
            text = log.read_text(encoding="utf-8")
            self.assertIn("audit subprocess.Popen:", text)
            self.assertIn("prlctl list -a -j", text)

    def test_an_expected_refusal_does_not_count_as_a_suite_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "audit.log"
            env = {"VMB_PRL_GUARD_EXPECT": "1", "PATH": "/usr/bin"}
            with mock.patch.dict(os.environ, {"VMB_PRL_AUDIT_LOG": str(log)}):
                with self.assertRaises(RuntimeError):
                    audit_hook("subprocess.Popen", ("prlsrvctl", ["prlsrvctl", "info"], None, env))
            self.assertFalse(log.exists())

    def test_other_programs_pass(self) -> None:
        audit_hook("subprocess.Popen", ("/bin/bash", ["/bin/bash", "-c", "true"], None, None))


class ServiceSingletonTests(unittest.TestCase):
    def test_the_factory_builds_a_client_without_spawning(self) -> None:
        import parallels_mcp.services as services
        from parallels_mcp.vm import VmService

        patch_services_module(services)
        real = services._vmb_real_new_vm_service
        client = real()
        self.assertIsInstance(client, VmService)

    def test_importing_the_server_does_not_build_a_real_vm_service(self) -> None:
        code = (
            "import parallels_mcp.services as services\n"
            "from tests.prl_guard import patch_services_module, RefusingVmService\n"
            "patch_services_module(services)\n"
            "from parallels_mcp import server\n"
            "from parallels_mcp.vm import VmService\n"
            "vms = server.S.vms\n"
            "assert isinstance(vms, RefusingVmService), type(vms)\n"
            "assert not isinstance(vms, VmService)\n"
            "import asyncio\n"
            "try:\n"
            "    asyncio.run(vms.inventory())\n"
            "except AssertionError as exc:\n"
            "    assert 'prlctl' in str(exc)\n"
            "else:\n"
            "    raise SystemExit('inventory did not fail')\n"
        )
        env = os.environ.copy()
        env.pop("VMB_PRL_GUARD_EXPECT", None)
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=False)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_the_refusing_service_fails_before_any_host_command(self) -> None:
        service = RefusingVmService()
        with self.assertRaises(AssertionError) as caught:
            asyncio.run(service.list_vms())
        self.assertIn("host VM inventory", str(caught.exception))


@unittest.skipUnless(os.environ.get("VMB_PRL_GUARD") == "1", "scripts/run-tests.sh installs the prlctl audit hook")
class InstalledHookTests(unittest.TestCase):
    def test_spawning_prlctl_trips_the_audit_hook(self) -> None:
        env = os.environ.copy()
        env["VMB_PRL_GUARD_EXPECT"] = "1"
        with self.assertRaises(RuntimeError) as caught:
            subprocess.run(["prlctl", "list", "-a", "-j"], env=env, capture_output=True, check=False)
        self.assertIn("prlctl", str(caught.exception))
        self.assertIn("must not spawn", str(caught.exception))


@unittest.skipUnless(os.environ.get("VMB_PRL_STUB_DIR"), "scripts/run-tests.sh installs the refusing prlctl stub")
class RefusingStubTests(unittest.TestCase):
    def test_the_stub_logs_argv_and_caller_then_fails(self) -> None:
        stub_dir = os.environ["VMB_PRL_STUB_DIR"]
        stub = os.path.join(stub_dir, "prlctl")
        self.assertTrue(os.access(stub, os.X_OK), stub)
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "invocations.log"
            env = os.environ.copy()
            env["VMB_PRL_STUB_LOG"] = str(log)
            result = subprocess.run(
                ["/bin/sh", stub, "list", "-a", "-j"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("refusing", result.stderr)
            text = log.read_text(encoding="utf-8")
        self.assertIn("argv: prlctl list -a -j", text)
        self.assertIn("caller:", text)
        self.assertGreater(len(text.split("caller:", 1)[1].strip()), 0)


class GuardWiringTests(unittest.TestCase):
    def test_ci_runs_the_suite_through_the_prlctl_guard(self) -> None:
        root = Path(__file__).resolve().parents[1]
        ci = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("bash scripts/run-tests.sh", ci)
        self.assertIn("COVERAGE_SOURCE: parallels_mcp", ci)
        self.assertIn('VMB_SKIP_INSTALL: "1"', ci)
        self.assertNotIn("unittest discover", ci)
        self.assertIn("coverage report -m", ci)
        self.assertIn("coverage xml", ci)
        self.assertNotIn("secrets.", ci)

    def test_readme_says_bare_discover_has_no_prlctl_guard(self) -> None:
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("hermetic", readme)
        self.assertIn("no prlctl guard", readme)
        self.assertIn("`make test` runs `scripts/run-tests.sh`", readme)
        self.assertIn("`VMB_LIVE_HOST=1` enables the live host checks", readme)

    def test_site_workflow_stays_manual(self) -> None:
        site = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "site.yml").read_text(encoding="utf-8")
        header = site.split("jobs:", 1)[0]
        self.assertIn("workflow_dispatch:", header)
        self.assertNotIn("pull_request:", header)
        self.assertNotIn("push:", header)
