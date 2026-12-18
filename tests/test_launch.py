"""The bundled interpreter must not import a checkout sitting in the current directory."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from parallels_mcp import __version__
from parallels_mcp.launch import interpreter_is_bundled, isolate_bundled_interpreter, module_command

ROOT = Path(__file__).resolve().parents[1]
BUNDLED = "/Applications/VMBridge.app/Contents/Resources/python/bin/python3"


class InterpreterTests(unittest.TestCase):
    def test_the_app_copy_is_bundled(self) -> None:
        self.assertTrue(interpreter_is_bundled(BUNDLED))
        self.assertTrue(interpreter_is_bundled("/Users/me/VMBridge.app/Contents/Resources/python/bin/python3.12"))

    def test_a_normal_interpreter_is_not_bundled(self) -> None:
        self.assertFalse(interpreter_is_bundled(sys.executable))
        self.assertFalse(interpreter_is_bundled("/usr/bin/python3"))
        self.assertFalse(interpreter_is_bundled("/tmp/python/bin/python3"))

    def test_module_command_passes_safe_path_only_for_the_bundle(self) -> None:
        self.assertEqual(module_command("parallels_mcp", executable=BUNDLED), [BUNDLED, "-B", "-P", "-m", "parallels_mcp"])
        self.assertEqual(
            module_command("parallels_mcp.native.worker", executable=BUNDLED),
            [BUNDLED, "-B", "-P", "-m", "parallels_mcp.native.worker"],
        )
        self.assertEqual(module_command("parallels_mcp", executable=sys.executable), [sys.executable, "-B", "-m", "parallels_mcp"])

    def test_isolation_is_a_no_op_outside_the_bundle(self) -> None:
        with mock.patch.dict(os.environ, {"PYTHONPATH": "/tmp/checkout"}, clear=False):
            before = os.environ.get("PYTHONSAFEPATH")
            isolate_bundled_interpreter()
            self.assertEqual(os.environ["PYTHONPATH"], "/tmp/checkout")
            self.assertEqual(os.environ.get("PYTHONSAFEPATH"), before)

    def test_isolation_clears_a_checkout_path_for_children(self) -> None:
        env = {"PYTHONPATH": "/tmp/checkout", "PYTHONSAFEPATH": "", "PYTHONNOUSERSITE": ""}
        with mock.patch("parallels_mcp.launch.sys.executable", BUNDLED), mock.patch.dict(os.environ, env, clear=False):
            isolate_bundled_interpreter()
            self.assertEqual(os.environ["PYTHONSAFEPATH"], "1")
            self.assertEqual(os.environ["PYTHONNOUSERSITE"], "1")
            self.assertNotIn("PYTHONPATH", os.environ)


class LauncherScriptTests(unittest.TestCase):
    def test_notarization_zips_the_app_before_submit_and_staples_before_the_dmg(self) -> None:
        script = (ROOT / "scripts" / "build-macos-app.sh").read_text(encoding="utf-8")
        zip_line = script.index('ditto -c -k --keepParent "$APP"')
        app_submit = script.index('notarize_submit_wait "$app_zip"')
        app_staple = script.index('xcrun stapler staple "$APP"')
        app_validate = script.index('xcrun stapler validate "$APP"')
        dmg_heading = script.index('echo "==> Creating $DMG"')
        dmg_submit = script.index('notarize_submit_wait "$DMG"')
        dmg_staple = script.rindex('xcrun stapler staple "$DMG"')
        dmg_validate = script.rindex('xcrun stapler validate "$DMG"')
        self.assertLess(zip_line, app_submit)
        self.assertLess(app_submit, app_staple)
        self.assertLess(app_staple, app_validate)
        self.assertLess(app_validate, dmg_heading)
        self.assertLess(dmg_heading, dmg_submit)
        self.assertLess(dmg_submit, dmg_staple)
        self.assertLess(dmg_staple, dmg_validate)
        self.assertIn('[[ "$status" != "Accepted" ]]', script)

    def test_the_bundled_cli_and_mcp_launcher_pass_safe_path(self) -> None:
        script = (ROOT / "scripts" / "build-macos-app.sh").read_text(encoding="utf-8")
        start = script.index("<<'LAUNCH'")
        launcher = script[start : script.index("\nLAUNCH\n", start)]
        self.assertIn("export PYTHONSAFEPATH=1", launcher)
        self.assertIn("unset PYTHONPATH", launcher)
        self.assertIn('exec "$PY" -B -P -m parallels_mcp "$@"', launcher)
        self.assertNotIn('exec "$PY" -m parallels_mcp "$@"', launcher)


class WorkerSpawnTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_bundled_worker_is_started_with_safe_path(self) -> None:
        from parallels_mcp.native.client import NativeClient

        client = NativeClient(python=BUNDLED)
        started: dict = {}

        async def fake_exec(*argv, **kwargs):
            started["argv"] = argv
            started["env"] = kwargs["env"]
            process = mock.Mock()
            process.returncode = None
            process.pid = 1
            return process

        with mock.patch.dict(os.environ, {"PYTHONPATH": "/tmp/checkout"}, clear=False), mock.patch(
            "parallels_mcp.native.client.asyncio.create_subprocess_exec", fake_exec
        ):
            await client._spawn()
        self.assertEqual(started["argv"], (BUNDLED, "-B", "-P", "-m", "parallels_mcp.native.worker"))
        self.assertEqual(started["env"]["PYTHONSAFEPATH"], "1")
        self.assertEqual(started["env"]["PYTHONNOUSERSITE"], "1")
        self.assertNotIn("PYTHONPATH", started["env"])


class BundleSymlinkTests(unittest.TestCase):
    def test_console_script_removal_drops_dangling_links_and_the_build_refuses_the_rest(self) -> None:
        script = (ROOT / "scripts" / "build-macos-app.sh").read_text(encoding="utf-8")
        removal = 'find "$STAGE/Contents/Resources/python/bin" -type l ! -exec test -e {} \\; -print -delete'
        self.assertIn(removal, script)
        self.assertLess(script.index(removal), script.index("refuse_dangling_symlinks \"$STAGE\""))
        self.assertLess(script.index("refuse_dangling_symlinks \"$STAGE\""), script.index("==> Signing"))
        verify = script.index('codesign --verify --deep --strict "$APP"')
        self.assertLess(script.rindex('refuse_dangling_symlinks "$APP"', 0, verify), verify)
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "python" / "bin"
            bindir.mkdir(parents=True)
            (bindir / "2to3-3.12").write_text("#!/usr/bin/python3\n", encoding="utf-8")
            (bindir / "python3.12").write_text("#!/usr/bin/python3\n", encoding="utf-8")
            (bindir / "2to3").symlink_to("2to3-3.12")
            (bindir / "python3").symlink_to("python3.12")
            (bindir / "2to3-3.12").unlink()
            elsewhere = Path(tmp) / "Resources"
            elsewhere.mkdir()
            (elsewhere / "gone").symlink_to("missing")
            removed = subprocess.check_output(
                ["find", str(bindir), "-type", "l", "!", "-exec", "test", "-e", "{}", ";", "-print", "-delete"],
                text=True,
            )
            self.assertIn("2to3", removed)
            self.assertTrue((bindir / "python3").is_symlink())
            self.assertFalse((bindir / "2to3").exists())
            leftover = subprocess.check_output(
                ["find", tmp, "-type", "l", "!", "-exec", "test", "-e", "{}", ";", "-print"],
                text=True,
            ).strip().splitlines()
            self.assertEqual(leftover, [str(elsewhere / "gone")])

    def test_the_app_version_flag_includes_the_stamped_commit(self) -> None:
        script = (ROOT / "scripts" / "build-macos-app.sh").read_text(encoding="utf-8")
        self.assertIn("<key>VMBridgeCommit</key>", script)
        main = (ROOT / "macos" / "Sources" / "ParallelsProMCP" / "App" / "Main.swift").read_text(encoding="utf-8")
        self.assertIn("AppVersion.commandVersion", main)
        version = (ROOT / "macos" / "Sources" / "ParallelsProMCP" / "App" / "AppDelegate.swift").read_text(encoding="utf-8")
        self.assertIn('info?["VMBridgeCommit"]', version)
        self.assertIn('return "VMBridge \\(version) (\\(commit))"', version)


class VersionTests(unittest.TestCase):
    def test_the_package_version_is_the_changelog_release(self) -> None:
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertEqual(__version__, "1.1.0")
        self.assertIn(f"## [{__version__}] ", changelog)
        site = (ROOT / "site" / "build_site.py").read_text(encoding="utf-8")
        self.assertIn(f'version = "{__version__}"', site)



class BuildNumberTests(unittest.TestCase):
    """CFBundleVersion must grow with every release, wherever the build ran (Sparkle compares it)."""

    def _snippet(self) -> str:
        script = (ROOT / "scripts" / "build-macos-app.sh").read_text(encoding="utf-8")
        start = script.index('if [[ ! "$VERSION" =~')
        end = script.index("BUILD_NUMBER=$(( 10#$BUILD_NUMBER ))") + len("BUILD_NUMBER=$(( 10#$BUILD_NUMBER ))")
        return script[start:end]

    def _run(self, version: str, override: str | None = None, run_number: str | None = "7") -> subprocess.CompletedProcess:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "VERSION": version}
        if override is not None:
            env["VMB_BUILD_NUMBER"] = override
        if run_number is not None:
            env["GITHUB_RUN_NUMBER"] = run_number
        code = self._snippet() + '\necho "$BUILD_NUMBER"\n'
        return subprocess.run(["bash", "-c", code], env=env, capture_output=True, text=True, timeout=30)

    def test_the_build_number_comes_from_the_version(self) -> None:
        for version, expected in (("1.0.0", "10000"), ("1.0.2", "10002"), ("1.2.10", "10210"), ("2.0.0", "20000")):
            result = self._run(version)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), expected)

    def test_a_ci_run_number_does_not_change_it(self) -> None:
        self.assertNotIn("GITHUB_RUN_NUMBER", (ROOT / "scripts" / "build-macos-app.sh").read_text(encoding="utf-8"))
        self.assertEqual(self._run("1.0.2", run_number="1").stdout.strip(), "10002")
        self.assertEqual(self._run("1.0.2", run_number=None).stdout.strip(), "10002")

    def test_the_shipped_1_0_0_build_is_lower(self) -> None:
        # The live appcast shipped 1.0.0 as sparkle:version 1.
        self.assertGreater(int(self._run(__version__).stdout.strip()), 1)

    def test_an_override_must_equal_the_derived_number(self) -> None:
        self.assertEqual(self._run("1.0.2", override="10002").stdout.strip(), "10002")
        # An empty override means unset, so the derived number is used.
        self.assertEqual(self._run("1.0.2", override="").stdout.strip(), "10002")
        # 10003 is what 1.0.3 derives, so raising 1.0.2 to it would hide 1.0.3 from Sparkle.
        for bad in ("1", "10001", "10003", "99999", "abc"):
            result = self._run("1.0.2", override=bad)
            self.assertNotEqual(result.returncode, 0, bad)
            self.assertIn("VMB_BUILD_NUMBER", result.stderr)

    def test_consecutive_patches_never_share_a_number(self) -> None:
        a = int(self._run("1.0.2", override="10002").stdout.strip())
        b = int(self._run("1.0.3").stdout.strip())
        self.assertLess(a, b)
        self.assertNotEqual(self._run("1.0.2", override=str(b)).returncode, 0)

    def test_a_version_that_cannot_be_numbered_fails(self) -> None:
        for bad in ("1.0", "1.0.2b1", "1.100.0", "1.0.100"):
            result = self._run(bad)
            self.assertNotEqual(result.returncode, 0, bad)
            self.assertIn("error:", result.stderr)

    def test_the_plist_uses_it(self) -> None:
        script = (ROOT / "scripts" / "build-macos-app.sh").read_text(encoding="utf-8")
        self.assertIn("<key>CFBundleVersion</key>\n    <string>$BUILD_NUMBER</string>", script)


if __name__ == "__main__":
    unittest.main()
