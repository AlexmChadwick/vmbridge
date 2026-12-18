"""Window, launch, and file-search scripts. No VM: the guest shell is checked here."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path

from parallels_mcp.computer import Geometry
from parallels_mcp.desktop import (
    NO_DESKTOP_HINT,
    NO_DESKTOP_SESSION,
    WMCTRL_INSTALL,
    classify_open,
    cursor_report,
    explain_windows_failure,
    find_files,
    find_files_script,
    find_pattern,
    focus_script,
    open_script,
    open_target,
    parse_paths,
    parse_windows,
    wait_for_window,
    window_matches,
    windows,
    windows_script,
)
from parallels_mcp.guest import GuestExecResult

from tests.guest_env import empty_tool_path


class ParseTests(unittest.TestCase):
    def test_window_lines_keep_focus_id_and_class(self) -> None:
        stdout = "Firefox\tInbox - Mozilla\t1\t0x03a0000a\tfirefox.Firefox\n# comment\nbad line\n\t\t0\n"
        windows = parse_windows(stdout)
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0]["app"], "Firefox")
        self.assertTrue(windows[0]["focused"])
        self.assertEqual(windows[0]["id"], "0x03a0000a")
        self.assertEqual(windows[0]["class"], "firefox.Firefox")

    def test_a_window_matches_app_title_or_class_without_case(self) -> None:
        window = {"app": "GNOME Terminal", "title": "bash", "class": "gnome-terminal.Gnome-terminal"}
        self.assertTrue(window_matches(window, "terminal"))
        self.assertTrue(window_matches(window, "BASH"))
        self.assertTrue(window_matches(window, "gnome-terminal"))
        self.assertFalse(window_matches(window, "Firefox"))
        self.assertFalse(window_matches(window, "   "))

    def test_paths_drop_blank_lines(self) -> None:
        self.assertEqual(parse_paths("a\n\n b \n"), ["a", "b"])

    def test_a_url_is_not_an_app_name(self) -> None:
        self.assertEqual(classify_open("https://example.com/a", "auto"), ("https://example.com/a", "url"))
        self.assertEqual(classify_open("Safari", "auto"), ("Safari", "app"))
        with self.assertRaises(ValueError):
            classify_open("not a url", "url")

    def test_a_file_name_is_not_a_path_and_plain_names_are_wrapped(self) -> None:
        self.assertEqual(find_pattern("notes", exact=False), "*notes*")
        self.assertEqual(find_pattern("notes", exact=True), "notes")
        self.assertEqual(find_pattern("*.pdf", exact=True), "*.pdf")
        with self.assertRaises(ValueError):
            find_pattern("../etc/passwd", exact=True)

    def test_an_unknown_pointer_says_so(self) -> None:
        geometry = Geometry.fit(2000, 1000, 1000, 500)
        unknown = cursor_report(geometry, None)
        self.assertFalse(unknown["known"])
        known = cursor_report(geometry, (1000, 500))
        self.assertEqual((known["x"], known["y"]), (500, 250))
        self.assertEqual((known["screen_x"], known["screen_y"]), (1000, 500))


# The Linux launch script asks pgrep, ps, and wmctrl whether the app is running.
# Those are stubbed over a fake process table (one name per line) so a slow or
# stalled host ps cannot hang the test, and the result does not depend on what
# else the host happens to be running.
LAUNCH_TIMEOUT = 5
_STUBS = {
    "pgrep": '#!/bin/sh\nfor a; do n=$a; done\ngrep -Fxq -- "$n" "$VMB_TEST_PROCS"\n',
    "ps": '#!/bin/sh\ncat "$VMB_TEST_PROCS"\n',
    "wmctrl": "#!/bin/sh\nexit 0\n",
    "gtk-launch": '#!/bin/sh\nprintf \'%s\\n\' "$@" >> "$VMB_TEST_CALLS/gtk-launch"\nexit 1\n',
    "setsid": '#!/bin/sh\nexec "$@"\n',
}


def _run_launch(
    tmp: Path, name: str, *, launcher: str | None = None, procs: list[str] = ()
) -> subprocess.CompletedProcess | None:
    """Run open_script("linux", name) under the stubs. None means it did not finish in time."""
    bin_dir = tmp / "bin"
    calls = tmp / "calls"
    bin_dir.mkdir()
    calls.mkdir()
    (tmp / "procs").write_text("".join(f"{p}\n" for p in procs))
    for tool, body in _STUBS.items():
        (bin_dir / tool).write_text(body)
    if launcher:
        (bin_dir / name).write_text(launcher)
    for item in bin_dir.iterdir():
        item.chmod(0o755)
    env = dict(os.environ)
    env.update(PATH=f"{bin_dir}:/usr/bin:/bin", VMB_TEST_PROCS=str(tmp / "procs"), VMB_TEST_CALLS=str(calls))
    script = open_script("linux", name, "app")
    # Its own process group, so a stalled probe and anything it started can be killed together.
    proc = subprocess.Popen(["bash", "-c", script], cwd=tmp, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        stdout, stderr = proc.communicate(timeout=LAUNCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        for pipe in (proc.stdout, proc.stderr):
            pipe.close()
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


def _calls(tmp: Path, tool: str) -> list[str]:
    log = tmp / "calls" / tool
    return log.read_text().splitlines() if log.exists() else []


class ScriptSafetyTests(unittest.TestCase):
    def test_a_hostile_file_name_is_not_executed(self) -> None:
        name = "foo'; touch pwned"
        with tempfile.TemporaryDirectory() as tmp:
            script = find_files_script("linux", name, root=tmp, limit=5, exact=True)
            result = subprocess.run(["bash", "-c", script], cwd=tmp, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((Path(tmp) / "pwned").exists())
            self.assertNotIn("pwned", result.stdout)

    def test_a_hostile_app_name_is_not_executed(self) -> None:
        name = "app; touch pwned"
        with tempfile.TemporaryDirectory() as tmp:
            result = _run_launch(Path(tmp), name)
            # Checked first so a stalled probe still proves the name never ran.
            self.assertFalse((Path(tmp) / "pwned").exists())
            if result is None:
                self.fail(f"the launch script did not finish within {LAUNCH_TIMEOUT} s even though every probe is stubbed")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(_calls(Path(tmp), "gtk-launch"), [name])

    def test_a_launcher_that_hands_off_to_a_helper_counts_as_launched(self) -> None:
        # gnome-terminal exits once gnome-terminal-server is up; the helper is what keeps running.
        launcher = '#!/bin/sh\necho vmbfakeapp-server >> "$VMB_TEST_PROCS"\n'
        with tempfile.TemporaryDirectory() as tmp:
            result = _run_launch(Path(tmp), "vmbfakeapp", launcher=launcher)
        if result is None:
            self.fail(f"the launch script did not finish within {LAUNCH_TIMEOUT} s even though every probe is stubbed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("launched", result.stdout)

    def test_a_name_that_only_prefixes_another_process_is_not_launched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = _run_launch(Path(tmp), "slee", procs=["sleep"])
        if result is None:
            self.fail(f"the launch script did not finish within {LAUNCH_TIMEOUT} s even though every probe is stubbed")
        self.assertNotEqual(result.returncode, 0)

    def test_focus_ids_are_rejected_unless_they_look_like_ids(self) -> None:
        with self.assertRaises(ValueError):
            focus_script("linux", app=None, title=None, window_id="0x1;rm")
        with self.assertRaises(ValueError):
            focus_script("windows", app=None, title=None, window_id="1;calc")
        linux = focus_script("linux", app=None, title=None, window_id="0x03a0000a")
        self.assertIn("wmctrl -ia 0x03a0000a", linux)
        self.assertNotIn(";", linux.rsplit("fi\n", 1)[-1])
        self.assertIn(WMCTRL_INSTALL, linux)
        self.assertIn(NO_DESKTOP_SESSION, linux)
        windows = focus_script("windows", app=None, title="O'Brien", window_id=None)
        self.assertIn("AppActivate('O''Brien')", windows)
        self.assertNotIn("O'Brien.'", windows)

    def test_macos_and_windows_launch_commands_quote_the_target(self) -> None:
        self.assertEqual(open_script("macos", "Google Chrome", "app"), "open -a 'Google Chrome'")
        self.assertIn("Start-Process -FilePath 'calc''; notepad'", open_script("windows", "calc'; notepad", "app"))

    def test_each_family_has_a_listing_script(self) -> None:
        for family in ("macos", "linux", "windows"):
            script = windows_script(family)
            self.assertTrue(script.strip(), family)
        with self.assertRaises(ValueError):
            windows_script("other")


class _Guest:
    def __init__(self, family: str, answers: list[tuple[bool, str, str]]) -> None:
        self.family = family
        self.answers = list(answers)
        self.scripts: list[str] = []
        self.vms = self

    async def os_family(self, _uuid: str) -> str:
        return self.family

    async def session(self, _uuid: str, **_kwargs: object):
        from parallels_mcp.guest import GuestSession

        if getattr(self, "signed_in", True) is False:
            return GuestSession(user="dev", uid=1000, home="/home/dev", signed_in=False)
        return GuestSession(user="dev", uid=1000, home="/home/dev", signed_in=True)

    async def run_shell(self, vm: str, script: str, **_kwargs: object) -> GuestExecResult:
        self.scripts.append(script)
        ok, stdout, stderr = self.answers.pop(0)
        return GuestExecResult(
            vm=vm,
            uuid=vm,
            command=["sh", "-c", "script"],
            returncode=0 if ok else 1,
            ok=ok,
            stdout=stdout,
            stderr=stderr,
            ran_as="user",
        )


class RunnerTests(unittest.TestCase):
    def test_wait_for_window_returns_the_list_when_it_appears_and_polls_once_a_second(self) -> None:
        guest = _Guest(
            "linux",
            [
                (True, "Firefox\tinbox\t1\t0x1\tfirefox.Firefox\n", ""),
                (True, "Terminal\tbash\t1\t0x2\tgnome-terminal\n", ""),
            ],
        )
        slept: list[float] = []

        async def pause(seconds: float) -> None:
            slept.append(seconds)

        found = asyncio.run(wait_for_window(guest, "vm-1", "Terminal", timeout_s=30, pause=pause))  # type: ignore[arg-type]
        self.assertTrue(found["matched"])
        self.assertEqual(found["windows"][0]["app"], "Terminal")
        self.assertEqual(slept, [1.0])
        self.assertEqual(len(guest.scripts), 2)

    def test_wait_for_window_times_out_with_the_last_list_and_does_not_hide_wmctrl_errors(self) -> None:
        guest = _Guest("linux", [(True, "Firefox\tinbox\t1\t0x1\tfirefox\n", "")])
        slept: list[float] = []

        async def pause(seconds: float) -> None:
            slept.append(seconds)

        missed = asyncio.run(wait_for_window(guest, "vm-1", "Terminal", timeout_s=0, pause=pause))  # type: ignore[arg-type]
        self.assertFalse(missed["matched"])
        self.assertEqual(missed["windows"][0]["app"], "Firefox")
        self.assertEqual(slept, [])

        missing = _Guest("linux", [(False, "", "wmctrl: command not found")])
        with self.assertRaises(ValueError) as caught:
            asyncio.run(wait_for_window(missing, "vm-1", "Terminal", timeout_s=30, pause=pause))  # type: ignore[arg-type]
        self.assertTrue(str(caught.exception).startswith(WMCTRL_INSTALL))
        self.assertEqual(len(missing.scripts), 1)

        signed_out = _Guest("linux", [(False, "", "Cannot open display.")])

        async def run_shell(vm: str, script: str, **kwargs: object) -> GuestExecResult:
            result = await _Guest.run_shell(signed_out, vm, script, **kwargs)
            return result.model_copy(update={"note": "nobody is signed in to the guest desktop; ran as dev without a desktop session"})

        signed_out.run_shell = run_shell  # type: ignore[method-assign]
        with self.assertRaises(ValueError) as caught:
            asyncio.run(wait_for_window(signed_out, "vm-1", "Terminal", timeout_s=30, pause=pause))  # type: ignore[arg-type]
        self.assertEqual(str(caught.exception), NO_DESKTOP_HINT)
        self.assertEqual(len(signed_out.scripts), 1)

    def test_listing_parses_the_guest_output(self) -> None:
        guest = _Guest("linux", [(True, "Terminal\tbuild\t1\t0x10\tterminal.Terminal\n", "")])
        found = asyncio.run(windows(guest, "vm-1"))  # type: ignore[arg-type]
        self.assertEqual(found["action"], "list")
        self.assertEqual(found["windows"][0]["title"], "build")
        self.assertIn("wmctrl", guest.scripts[0])

    def test_focus_runs_before_the_list_and_a_failure_is_reported(self) -> None:
        guest = _Guest("linux", [(False, "", "wmctrl is not installed in the guest.")])
        with self.assertRaises(ValueError) as caught:
            asyncio.run(windows(guest, "vm-1", focus_title="build"))  # type: ignore[arg-type]
        self.assertTrue(str(caught.exception).startswith(WMCTRL_INSTALL))
        self.assertEqual(len(guest.scripts), 1)

    def test_a_missing_session_is_named_even_when_the_tool_error_is_not(self) -> None:
        guest = _Guest("linux", [(False, "", "Cannot open display.")])
        guest_note = guest

        async def run_shell(vm: str, script: str, **kwargs: object) -> GuestExecResult:
            result = await _Guest.run_shell(guest_note, vm, script, **kwargs)
            return result.model_copy(update={"note": "nobody is signed in to the guest desktop; ran as dev without a desktop session"})

        guest.run_shell = run_shell  # type: ignore[method-assign]
        with self.assertRaises(ValueError) as caught:
            asyncio.run(windows(guest, "vm-1"))  # type: ignore[arg-type]
        self.assertEqual(str(caught.exception), NO_DESKTOP_HINT)

    def test_linux_scripts_name_a_missing_tool_and_a_missing_session(self) -> None:
        stub = empty_tool_path()
        stub.with_shell_and_python()
        self.addCleanup(stub.cleanup)
        bare = stub.environ()
        listed = subprocess.run(
            ["bash", "-c", windows_script("linux")], capture_output=True, text=True, timeout=10, env=bare
        )
        self.assertEqual(listed.returncode, 3)
        self.assertIn(NO_DESKTOP_SESSION, listed.stderr)
        with_display = stub.environ(DISPLAY=":0")
        missing = subprocess.run(
            ["bash", "-c", windows_script("linux")], capture_output=True, text=True, timeout=10, env=with_display
        )
        self.assertEqual(missing.returncode, 3)
        self.assertIn(WMCTRL_INSTALL, missing.stderr)
        self.assertEqual(
            explain_windows_failure(
                GuestExecResult(
                    vm="v",
                    uuid="v",
                    command=["sh"],
                    returncode=1,
                    ok=False,
                    stdout="",
                    stderr="wmctrl: command not found",
                ),
                "fallback",
            ),
            WMCTRL_INSTALL,
        )

    def test_open_and_find_use_the_guest_family(self) -> None:
        guest = _Guest("macos", [(True, "", "")])
        opened = asyncio.run(open_target(guest, "vm-1", "https://example.com", kind="auto"))  # type: ignore[arg-type]
        self.assertEqual(opened["kind"], "url")
        self.assertIn("open https://example.com", guest.scripts[0])

        guest = _Guest("linux", [(True, "/home/dev/notes.txt\n", "")])
        found = asyncio.run(find_files(guest, "vm-1", "notes", root="/home/dev", limit=10))  # type: ignore[arg-type]
        self.assertEqual(found["paths"], ["/home/dev/notes.txt"])
        self.assertFalse(found["truncated"])
        self.assertIn("-name '*notes*'", guest.scripts[0])
