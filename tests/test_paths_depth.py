"""State paths, outbox, and atomic private writes."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from parallels_mcp.paths import APP_NAME, claim_state_dir, jobs_dir, notes_dir, outbox_dir, write_private


class WritePrivateTests(unittest.TestCase):
    def test_a_write_is_replaced_atomically_and_only_the_owner_can_read(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="vmb-paths-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        target = root / "nested" / "secret.json"
        write_private(target, '{"ok": true}\n')
        self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}\n')
        self.assertEqual(oct(target.stat().st_mode & 0o777), oct(0o600))
        write_private(target, "replaced")
        self.assertEqual(target.read_text(encoding="utf-8"), "replaced")
        temps = list(target.parent.glob(f".{target.name}.*.tmp"))
        self.assertFalse(temps)

    def test_a_failed_write_does_not_leave_a_temp_file(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="vmb-paths-fail-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        target = root / "secret.json"

        def explode(fd: int, flags: int, mode: int = 0o600) -> int:
            raise OSError("no space left")

        with mock.patch("parallels_mcp.paths.os.open", explode):
            with self.assertRaises(OSError):
                write_private(target, "x")
        self.assertFalse(target.exists())


class OutboxTests(unittest.TestCase):
    def test_create_false_returns_the_path_without_making_directories(self) -> None:
        home = Path(tempfile.mkdtemp(prefix="vmb-outbox-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(home, ignore_errors=True))
        with mock.patch("parallels_mcp.paths.Path.home", return_value=home):
            path = outbox_dir(create=False)
        self.assertEqual(path, home / "Downloads" / "From VMs")
        self.assertFalse(path.exists())

    def test_an_override_wins_over_the_default_downloads_folder(self) -> None:
        override = Path(tempfile.mkdtemp(prefix="vmb-outbox-custom-"))
        with mock.patch.dict(os.environ, {"VMBRIDGE_OUTBOX": str(override)}):
            path = outbox_dir(create=True)
        self.assertEqual(path, override)
        self.assertTrue(path.is_dir())


class DerivedDirTests(unittest.TestCase):
    def test_notes_and_jobs_live_under_the_state_dir(self) -> None:
        base = Path(tempfile.mkdtemp(prefix="vmb-state-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(base, ignore_errors=True))
        with mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": str(base)}):
            notes = notes_dir()
            jobs = jobs_dir()
        self.assertEqual(notes, base / "notes")
        self.assertEqual(jobs, base / "jobs")
        self.assertTrue(notes.is_dir())
        self.assertTrue(jobs.is_dir())


class ClaimStateDirTests(unittest.TestCase):
    def test_when_rename_fails_legacy_remains_usable(self) -> None:
        base = Path(tempfile.mkdtemp(prefix="vmb-claim-fail-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(base, ignore_errors=True))
        modern = base / APP_NAME
        legacy = base / "legacy"
        legacy.mkdir()
        (legacy / "notes.json").write_text("{}", encoding="utf-8")

        def boom(src, dst) -> None:
            raise OSError("busy")

        with mock.patch("parallels_mcp.paths.os.rename", side_effect=boom):
            path = claim_state_dir(modern, legacy)
        self.assertEqual(path, legacy)

    def test_is_dir_swallows_permission_errors(self) -> None:
        from parallels_mcp.paths import _is_dir

        with mock.patch.object(Path, "is_dir", side_effect=OSError("nope")):
            self.assertFalse(_is_dir(Path("/x")))

    def test_legacy_tree_is_renamed_when_modern_is_missing(self) -> None:
        base = Path(tempfile.mkdtemp(prefix="vmb-claim-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(base, ignore_errors=True))
        modern = base / "VMBridge"
        legacy = base / "legacy"
        legacy.mkdir()
        (legacy / "state.txt").write_text("ok", encoding="utf-8")
        result = claim_state_dir(modern, legacy)
        self.assertEqual(result, modern)
        self.assertTrue(modern.is_dir())
        self.assertFalse(legacy.exists())
        self.assertEqual((modern / "state.txt").read_text(encoding="utf-8"), "ok")

class StateDirOverrideTests(unittest.TestCase):
    def test_state_dir_honors_parallels_mcp_home(self) -> None:
        from parallels_mcp.paths import state_dir

        base = Path(tempfile.mkdtemp(prefix="vmb-state-root-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(base, ignore_errors=True))
        with mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": str(base)}):
            path = state_dir()
        self.assertEqual(path, base)
        self.assertTrue(path.is_dir())
