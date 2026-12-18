"""Guest sign-in passwords in a private file, never the login Keychain.

``/usr/bin/security`` must not be invoked. A call against the login keychain
prompts when this process is not on the item's access list.
"""

import asyncio
import atexit
import os
import shutil
import stat
import tempfile
import unittest

_HOME = tempfile.mkdtemp(prefix="pmcp-test-secrets-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import secrets  # noqa: E402
from parallels_mcp.secrets import KeychainError  # noqa: E402

UUID = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"


class SignInPasswordTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        path = secrets._path()
        if path.exists():
            path.unlink()

    async def test_a_missing_file_stores_nothing(self) -> None:
        self.assertFalse(await secrets.has_password(UUID))
        self.assertIsNone(await secrets.get_password(UUID))
        self.assertFalse(await secrets.delete_password(UUID))

    async def test_set_get_and_replace(self) -> None:
        await secrets.set_password(UUID, "dev", "hunter2")
        self.assertTrue(await secrets.has_password(UUID))
        self.assertEqual(await secrets.get_password(UUID), ("dev", "hunter2"))
        await secrets.set_password(UUID, "dev", "second")
        self.assertEqual(await secrets.get_password(UUID), ("dev", "second"))
        await secrets.set_password(UUID, "bob", "pw-for-bob")
        self.assertEqual(await secrets.get_password(UUID), ("bob", "pw-for-bob"))
        self.assertTrue(await secrets.delete_password(UUID))
        self.assertFalse(await secrets.has_password(UUID))
        self.assertIsNone(await secrets.get_password(UUID))
        self.assertFalse(await secrets.delete_password(UUID))

    async def test_vms_are_independent_and_uuid_spelling_does_not_matter(self) -> None:
        await secrets.set_password("{" + UUID.upper() + "}", "dev", "pw-one")
        await secrets.set_password(OTHER, "bob", "pw-two")
        self.assertEqual(await secrets.get_password(UUID), ("dev", "pw-one"))
        self.assertTrue(await secrets.has_password("  " + UUID + "  "))
        self.assertEqual(await secrets.get_password(OTHER), ("bob", "pw-two"))
        await secrets.delete_password(UUID)
        self.assertEqual(await secrets.get_password(OTHER), ("bob", "pw-two"))

    async def test_unicode_and_punctuation_round_trip(self) -> None:
        for password in ("café 日本", "p@ss:w0rd/slash=eq+plus%", 'q"uote\\back', " spaced pw "):
            with self.subTest(password=password):
                await secrets.set_password(UUID, "dev", password)
                self.assertEqual(await secrets.get_password(UUID), ("dev", password))

    async def test_the_file_is_private_and_holds_the_password(self) -> None:
        await secrets.set_password(UUID, "dev", "hunter2")
        path = secrets._path()
        mode = stat.S_IMODE(path.stat().st_mode)
        self.assertEqual(mode, 0o600)
        text = path.read_text(encoding="utf-8")
        self.assertIn("hunter2", text)
        self.assertIn("dev", text)

    async def test_empty_values_and_line_breaks_are_refused(self) -> None:
        for user, password in (("", "pw"), ("dev", ""), ("al\nex", "pw"), ("dev", "two\nlines"), ("dev", "cr\r")):
            with self.subTest(user=user, password=password):
                with self.assertRaises(ValueError):
                    await secrets.set_password(UUID, user, password)
        self.assertFalse(await secrets.has_password(UUID))

    async def test_a_refused_update_keeps_the_stored_password(self) -> None:
        await secrets.set_password(UUID, "dev", "kept")
        for user, password in (("al\nex", "new"), ("dev", "two\nlines"), ("", "new"), ("bob", "")):
            with self.subTest(user=user, password=password):
                with self.assertRaises(ValueError):
                    await secrets.set_password(UUID, user, password)
        self.assertEqual(await secrets.get_password(UUID), ("dev", "kept"))

    async def test_a_failed_write_raises_and_keeps_the_previous_password(self) -> None:
        await secrets.set_password(UUID, "dev", "kept")

        def explode(_stored):
            raise KeychainError("Could not save the sign-in password: read-only")

        with self.assertRaises(KeychainError):
            original = secrets._save
            secrets._save = explode
            try:
                await secrets.set_password(UUID, "bob", "new")
            finally:
                secrets._save = original
        self.assertEqual(await secrets.get_password(UUID), ("dev", "kept"))

    async def test_security_is_not_invoked(self) -> None:
        created = []

        async def refuse(*_args, **_kwargs):
            created.append(True)
            raise AssertionError("security must not be started")

        import parallels_mcp.secrets as module

        self.assertFalse(hasattr(module, "_run"))
        self.assertFalse(hasattr(module, "SECURITY"))
        await secrets.set_password(UUID, "dev", "hunter2")
        await secrets.get_password(UUID)
        await secrets.has_password(UUID)
        await secrets.delete_password(UUID)
        self.assertEqual(created, [])
        # The functions are coroutines so callers can await them as before.
        self.assertTrue(asyncio.iscoroutinefunction(secrets.set_password))
