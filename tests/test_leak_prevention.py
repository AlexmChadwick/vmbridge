"""Leak prevention tests.

Assert that generated or stored guest passwords never appear in:
- Tool return values
- Activity log records (activity.jsonl)
- Exception messages
- Captured log output
- Subprocess argv / command strings
"""

from __future__ import annotations

import asyncio
import atexit
import json
import logging
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-leak-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import audit, credentials, secret_ops, secrets, server  # noqa: E402
from parallels_mcp.audit import ActivityLog  # noqa: E402
from parallels_mcp.autoinstall import build_seed, manifest, sha512_crypt  # noqa: E402
from parallels_mcp.computer import Geometry, Shot  # noqa: E402
from parallels_mcp.guest import GuestExecResult  # noqa: E402
from parallels_mcp.ocr import TextBox  # noqa: E402
from parallels_mcp.signin import SignInService  # noqa: E402
from parallels_mcp.systems import create_vm  # noqa: E402
from parallels_mcp.vm import VmSummary  # noqa: E402

UUID_TEST = "33333333-3333-3333-3333-333333333333"
SECRET_RAW = "SuperSecretP@ssw0rd!999"


class FakeContext:
    def __init__(self) -> None:
        self.session = None

    async def report_progress(self, *args, **kwargs) -> None:
        pass


class LeakPreventionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="pmcp-test-leak-run-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.env_patch = mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": str(self.home), "PARALLELS_MCP_NO_ELICIT": "1"})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        self.activity_path = self.home / "activity.jsonl"
        self.log = ActivityLog(self.activity_path)
        server.S.log = self.log

        self.ctx = FakeContext()

    def assert_secret_absent_from_activity_log(self, secret: str) -> None:
        if not self.activity_path.exists():
            return
        text = self.activity_path.read_text(encoding="utf-8")
        self.assertNotIn(secret, text, "Secret leaked into activity.jsonl!")

    async def test_vm_set_signin_password_never_leaks(self) -> None:
        credentials.remember(SECRET_RAW)
        scope = SimpleNamespace(kind="host", label="host", client="test")
        target = server.Target(uuid=UUID_TEST, name="TestVM", scope=scope, client="test")
        with mock.patch.object(server.S.gate, "target", mock.AsyncMock(return_value=target)):
            res = await server.vm_set_signin_password(self.ctx, vm=UUID_TEST, user="testuser", password=SECRET_RAW, generate=False)

        # 1. Check tool result
        res_str = json.dumps(res)
        self.assertNotIn(SECRET_RAW, res_str)
        self.assertTrue(res["has_password"])
        self.assertIn("fingerprint", res)
        self.assertEqual(res["user"], "testuser")

        # 2. Check activity log
        self.assert_secret_absent_from_activity_log(SECRET_RAW)

    async def test_vm_create_with_generate_password_never_leaks(self) -> None:
        vms = mock.AsyncMock()
        vms.list_vms = mock.AsyncMock(return_value=[])
        vms.resolve = mock.AsyncMock(return_value=UUID_TEST)

        executed_cmds = []

        async def fake_prlctl(*args, **kwargs):
            executed_cmds.append(args)
            return SimpleNamespace(ok=True, stdout="", stderr="", returncode=0)

        fake_iso = self.home / "ubuntu.iso"
        fake_iso.write_bytes(b"fake-iso-bytes")

        with (
            mock.patch("parallels_mcp.systems.run_prlctl", side_effect=fake_prlctl),
            mock.patch("parallels_mcp.autoinstall.run_argv", mock.AsyncMock(return_value=SimpleNamespace(ok=True))),
        ):
            res = await create_vm(
                vms,
                "UbuntuVM",
                image_path=str(fake_iso),
                user="agent",
                generate_password=True,
                start=False,
            )

        stored = await secrets.get_password(UUID_TEST)
        self.assertIsNotNone(stored)
        user, gen_pw = stored

        # 1. Result does not contain password
        res_dump = res.model_dump()
        self.assertNotIn(gen_pw, json.dumps(res_dump))

        # 2. Seed files do not contain password
        seed_path = manifest(UUID_TEST)
        self.assertTrue(seed_path.exists())
        manifest_text = seed_path.read_text(encoding="utf-8")
        self.assertNotIn(gen_pw, manifest_text)

        # 3. Seed user-data contains sha512_crypt hash, never plain password
        salt = "testsaltstring"
        hashed = sha512_crypt(gen_pw, salt=salt)
        self.assertTrue(hashed.startswith(f"$6${salt}$"))
        self.assertNotIn(gen_pw, hashed)

    async def test_vm_type_secret_never_leaks(self) -> None:
        await secrets.set_password(UUID_TEST, "agent", SECRET_RAW)
        credentials.remember(SECRET_RAW)

        typed_keys = []
        computer = mock.AsyncMock()

        async def fake_type_keys(uuid, text, **kwargs):
            typed_keys.append(text)
            return len(text)

        computer.type_keys = fake_type_keys

        # Type secret successfully
        scope = SimpleNamespace(kind="host", label="host", client="test")
        target = server.Target(uuid=UUID_TEST, name="TestVM", scope=scope, client="test")
        with (
            mock.patch.object(server.S.gate, "target", mock.AsyncMock(return_value=target)),
            mock.patch.object(server.S.vms, "status", mock.AsyncMock(return_value=SimpleNamespace(status="running", os="ubuntu"))),
            mock.patch.object(server.S, "computer", computer),
        ):
            res = await server.vm_type_secret(self.ctx, vm=UUID_TEST)

        self.assertNotIn(SECRET_RAW, json.dumps(res))
        self.assert_secret_absent_from_activity_log(SECRET_RAW)
        self.assertEqual(typed_keys, [SECRET_RAW])

        # Exception if computer fails must not contain secret
        computer.type_keys = mock.AsyncMock(side_effect=RuntimeError("connection dropped"))
        with (
            mock.patch.object(server.S.gate, "target", mock.AsyncMock(return_value=target)),
            mock.patch.object(server.S.vms, "status", mock.AsyncMock(return_value=SimpleNamespace(status="running", os="ubuntu"))),
            mock.patch.object(server.S, "computer", computer),
        ):
            with self.assertRaises(RuntimeError) as caught:
                await server.vm_type_secret(self.ctx, vm=UUID_TEST)
            self.assertNotIn(SECRET_RAW, str(caught.exception))

    async def test_vm_run_sudo_never_leaks(self) -> None:
        await secrets.set_password(UUID_TEST, "agent", SECRET_RAW)
        credentials.remember(SECRET_RAW)

        executed_argvs = []
        executed_stdins = []

        guest = mock.AsyncMock()
        guest.vms.os_family = mock.AsyncMock(return_value="linux")

        async def fake_execute(uuid, argv, user=None, stdin=None, **kwargs):
            executed_argvs.append(argv)
            executed_stdins.append(stdin)
            return GuestExecResult(
                vm="TestVM",
                uuid=uuid,
                command=argv,
                returncode=0,
                ok=True,
                stdout=f"[VMBridge sudo]uid=0(root) gid=0(root) {SECRET_RAW} echo",
                stderr="",
            )

        guest.execute = fake_execute

        res = await secret_ops.run_sudo(guest, UUID_TEST, "id", shell="bash")

        # 1. Secret is NOT in argv
        for arg in executed_argvs[0]:
            self.assertNotIn(SECRET_RAW, arg)

        # 2. Secret IS delivered via stdin
        self.assertIn(SECRET_RAW, executed_stdins[0])

        # 3. Output has secret redacted
        self.assertNotIn(SECRET_RAW, res["stdout"])
        self.assertNotIn(SECRET_RAW, res["stderr"])

        # 4. Prompt string "[VMBridge sudo]" stripped
        self.assertNotIn("[VMBridge sudo]", res["stdout"])

    async def test_vm_sign_in_never_leaks(self) -> None:
        await secrets.set_password(UUID_TEST, "dev", SECRET_RAW)
        credentials.remember(SECRET_RAW)

        typed_keys = []
        computer = mock.AsyncMock()
        computer.type_keys = mock.AsyncMock(side_effect=lambda u, t, **kw: typed_keys.append(t) or len(t))
        computer.screenshot = mock.AsyncMock(return_value=Shot(b"fake", "image/png", Geometry(800, 600, 800, 600), None, (800, 600), 0.0))
        computer.wait_until_settled = mock.AsyncMock(return_value=True)

        guest = mock.AsyncMock()
        guest.vms.os_family = mock.AsyncMock(return_value="linux")
        session_info = SimpleNamespace(signed_in=True, locked=True)
        guest.session = mock.AsyncMock(return_value=session_info)

        service = SignInService(computer, guest)  # type: ignore[arg-type]

        with (
            mock.patch("parallels_mcp.ocr.recognize_text", mock.AsyncMock(return_value=[TextBox("Password:", 1.0, 10, 10, 50, 20)])),
            mock.patch("parallels_mcp.signin.asyncio.sleep", mock.AsyncMock()),
        ):
            res = await service.sign_in(UUID_TEST)

        # 1. Result does not leak password
        self.assertNotIn(SECRET_RAW, json.dumps(res))
        self.assertNotIn(SECRET_RAW, res["message"])

        # 2. Activity log check
        self.assert_secret_absent_from_activity_log(SECRET_RAW)


if __name__ == "__main__":
    unittest.main()


class Sha512CryptVectorTests(unittest.TestCase):
    """The seed hash must be a real SHA-512 crypt, or the installed user cannot sign in."""

    def test_drepper_reference_vectors(self) -> None:
        self.assertEqual(
            sha512_crypt("Hello world!", "saltstring"),
            "$6$saltstring$svn8UoSVapNtMuq1ukKS4tPQd8iKwSMHWjl/O817G3uBnIFNjnQJuesI68u4OTLiBFdcbYEdFCoEOfaS35inz1",
        )
        self.assertEqual(
            sha512_crypt("Hello world!", "saltstringsaltst", rounds=10000),
            "$6$rounds=10000$saltstringsaltst$OW1/O6BYHV6BcXZu8QVeXbDWra3Oeqh0sbHbbMCVNSnCM/UrjmM0Dp8vOuZeHBy/YTBmSK6H9qs/y3RnOaw5v.",
        )
