"""The VMBridge state folder replaces an older Application Support directory.

These tests pass an explicit directory. They do not call ``Path.home()``
unless the environment override is cleared inside the test, and then home is
a temporary directory.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from parallels_mcp.paths import APP_NAME, LEGACY_APP_NAME, claim_state_dir, state_dir

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "scripts" / "state-dir.sh"


class ClaimStateDirTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.modern = self.base / APP_NAME
        self.legacy = self.base / LEGACY_APP_NAME

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_legacy(self, name: str, text: str, mode: int = 0o600) -> Path:
        self.legacy.mkdir(parents=True, exist_ok=True)
        path = self.legacy / name
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path

    def test_a_previous_folder_moves_in_one_rename(self) -> None:
        self.write_legacy("activity.jsonl", "one\n")
        self.write_legacy("config.json", "{\"daemon_port\": 7865}\n")
        chosen = claim_state_dir(self.modern, self.legacy)
        self.assertEqual(chosen, self.modern)
        self.assertEqual((self.modern / "activity.jsonl").read_text(encoding="utf-8"), "one\n")
        self.assertEqual((self.modern / "config.json").read_text(encoding="utf-8"), "{\"daemon_port\": 7865}\n")
        self.assertFalse(self.legacy.exists())
        self.assertEqual(stat.S_IMODE((self.modern / "activity.jsonl").stat().st_mode), 0o600)
        again = claim_state_dir(self.modern, self.legacy)
        self.assertEqual(again, self.modern)
        self.assertTrue((self.modern / "activity.jsonl").is_file())

    def test_a_failed_rename_keeps_using_the_previous_folder(self) -> None:
        self.write_legacy("activity.jsonl", "stay\n")
        with mock.patch("parallels_mcp.paths.os.rename", side_effect=PermissionError("denied")):
            chosen = claim_state_dir(self.modern, self.legacy)
        self.assertEqual(chosen, self.legacy)
        self.assertEqual((self.legacy / "activity.jsonl").read_text(encoding="utf-8"), "stay\n")
        self.assertFalse(self.modern.exists())
        with mock.patch("parallels_mcp.paths.os.rename", side_effect=PermissionError("denied")):
            again = claim_state_dir(self.modern, self.legacy)
        self.assertEqual(again, self.legacy)

    def test_a_rename_lost_to_the_other_process_uses_the_folder_that_won(self) -> None:
        self.write_legacy("activity.jsonl", "loser\n")

        def winner(src: Path, dst: Path) -> None:
            Path(dst).mkdir()
            (Path(dst) / "activity.jsonl").write_text("winner\n", encoding="utf-8")
            raise FileNotFoundError(src)

        with mock.patch("parallels_mcp.paths.os.rename", side_effect=winner):
            chosen = claim_state_dir(self.modern, self.legacy)
        self.assertEqual(chosen, self.modern)
        self.assertEqual((self.modern / "activity.jsonl").read_text(encoding="utf-8"), "winner\n")

    def test_both_folders_keep_vmbridge_without_merging(self) -> None:
        self.modern.mkdir()
        (self.modern / "config.json").write_text("keep\n", encoding="utf-8")
        self.write_legacy("config.json", "old\n")
        chosen = claim_state_dir(self.modern, self.legacy)
        self.assertEqual(chosen, self.modern)
        self.assertEqual((self.modern / "config.json").read_text(encoding="utf-8"), "keep\n")
        self.assertEqual((self.legacy / "config.json").read_text(encoding="utf-8"), "old\n")

    def test_neither_folder_returns_vmbridge_without_creating_it(self) -> None:
        chosen = claim_state_dir(self.modern, self.legacy)
        self.assertEqual(chosen, self.modern)
        self.assertFalse(self.modern.exists())

    def test_state_dir_without_an_override_migrates_under_home(self) -> None:
        home = self.base / "home"
        legacy = home / "Library" / "Application Support" / LEGACY_APP_NAME
        legacy.mkdir(parents=True)
        legacy.chmod(0o700)
        (legacy / "activity.jsonl").write_text("test\n", encoding="utf-8")
        env = {key: value for key, value in os.environ.items() if key not in {"VMBRIDGE_HOME", "PARALLELS_MCP_HOME"}}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("parallels_mcp.paths.Path.home", return_value=home):
            chosen = state_dir()
        modern = home / "Library" / "Application Support" / APP_NAME
        self.assertEqual(chosen, modern)
        self.assertEqual((modern / "activity.jsonl").read_text(encoding="utf-8"), "test\n")
        self.assertFalse(legacy.exists())
        self.assertEqual(stat.S_IMODE(modern.stat().st_mode), 0o700)

    def test_an_environment_override_does_not_move_the_real_folder(self) -> None:
        home = self.base / "home"
        legacy = home / "Library" / "Application Support" / LEGACY_APP_NAME
        legacy.mkdir(parents=True)
        (legacy / "activity.jsonl").write_text("stay\n", encoding="utf-8")
        override = self.base / "override"
        with mock.patch.dict(os.environ, {"VMBRIDGE_HOME": str(override), "PARALLELS_MCP_HOME": str(self.base / "other")}):
            chosen = state_dir()
        self.assertEqual(chosen, override)
        self.assertTrue((legacy / "activity.jsonl").is_file())
        self.assertFalse((home / "Library" / "Application Support" / APP_NAME).exists())


class ShellClaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.base.chmod(0o700)
        self.tmp.cleanup()

    def claim(self, modern: Path, legacy: Path) -> str:
        completed = subprocess.run(
            ["bash", "-c", 'set -euo pipefail; source "$1"; claim_state_dir "$2" "$3"', "bash", str(SHELL), str(modern), str(legacy)],
            check=True,
            capture_output=True,
            text=True,
        )
        return completed.stdout.strip()

    def test_the_shell_moves_the_folder_and_is_idempotent(self) -> None:
        legacy = self.base / LEGACY_APP_NAME
        modern = self.base / APP_NAME
        legacy.mkdir()
        (legacy / "activity.jsonl").write_text("one\n", encoding="utf-8")
        self.assertEqual(self.claim(modern, legacy), str(modern))
        self.assertEqual((modern / "activity.jsonl").read_text(encoding="utf-8"), "one\n")
        self.assertFalse(legacy.exists())
        self.assertEqual(self.claim(modern, legacy), str(modern))

    def test_the_shell_falls_back_when_the_rename_fails(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        legacy = self.base / LEGACY_APP_NAME
        modern = self.base / "blocked" / APP_NAME
        legacy.mkdir()
        (legacy / "activity.jsonl").write_text("stay\n", encoding="utf-8")
        blocked = modern.parent
        blocked.mkdir()
        blocked.chmod(0o500)
        try:
            self.assertEqual(self.claim(modern, legacy), str(legacy))
            self.assertEqual((legacy / "activity.jsonl").read_text(encoding="utf-8"), "stay\n")
            self.assertFalse(modern.exists())
        finally:
            blocked.chmod(0o700)


class UserFacingNameTests(unittest.TestCase):
    def test_docs_and_the_app_do_not_show_the_old_product_name(self) -> None:
        files = [
            ROOT / "README.md",
            ROOT / "docs" / "CONTROL_API.md",
            ROOT / "docs" / "README.md",
            ROOT / "site" / "build_site.py",
            ROOT / "macos" / "Sources" / "ParallelsProMCP" / "Model" / "AppModel.swift",
        ]
        forbidden = ("Parallels Pro MCP", "ParallelsPro")
        for path in files:
            text = path.read_text(encoding="utf-8")
            for phrase in forbidden:
                self.assertNotIn(phrase, text, f"{path} still contains {phrase!r}")
        uninstall = (ROOT / "scripts" / "uninstall.sh").read_text(encoding="utf-8")
        for line in uninstall.splitlines():
            if "echo " in line:
                for phrase in forbidden:
                    self.assertNotIn(phrase, line, line)
