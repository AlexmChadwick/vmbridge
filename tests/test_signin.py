"""Signing in at a guest's login or lock screen with the Keychain password, and the guards around it."""

import asyncio
import atexit
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-signin-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
# Safety net: if anything here ever ran `security` by accident it would hit this missing file, not the login keychain.
os.environ.setdefault("PARALLELS_MCP_KEYCHAIN", os.path.join(_HOME, "never-created.keychain-db"))
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import secrets  # noqa: E402
from parallels_mcp.computer import Geometry, Shot  # noqa: E402
from parallels_mcp.guest import ISOLATED_MESSAGE, ISOLATION_UNVERIFIED_MESSAGE, GuestExecResult, GuestSession  # noqa: E402
from parallels_mcp.ocr import OcrTimeoutError, OcrUnavailableError, TextBox  # noqa: E402
from parallels_mcp.signin import MACOS_STATE, PASSWORD_PROMPT, WINDOWS_STATE, SignInError, SignInService  # noqa: E402
from tests.isolation_home import make_vm_home  # noqa: E402

UUID = "11111111-1111-1111-1111-111111111111"
PASSWORD = "hunter2-correct-horse"


def lines(*texts: str) -> list[TextBox]:
    return [TextBox(text, 1.0, 10, 10 + 30 * i, 200, 20) for i, text in enumerate(texts)]


def exec_result(stdout: str = "", returncode: int = 0) -> GuestExecResult:
    return GuestExecResult(vm="vm", uuid=UUID, command=["x"], returncode=returncode, ok=returncode == 0, stdout=stdout, stderr="")


def session(*, signed_in: bool = True, locked: bool = False) -> GuestSession:
    return GuestSession(user="dev", uid=1000, home="/home/dev", signed_in=signed_in, locked=locked)


class FakeComputer:
    """Records what sign-in does to the VM. Never touches a real display."""

    def __init__(self, width: int = 1920, height: int = 1080) -> None:
        self.geometry_value = Geometry(width, height, min(width, 1280), min(height, 720))
        self.calls: list[tuple[str, tuple, dict]] = []

    def _record(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))

    async def geometry(self, uuid: str, *args: Any, **kwargs: Any) -> Geometry:
        self._record("geometry", uuid)
        return self.geometry_value

    async def screenshot(self, uuid: str, **kwargs: Any) -> Shot:
        self._record("screenshot", uuid, **kwargs)
        return Shot(b"fake-png-bytes", "image/png", self.geometry_value, None, (1280, 720), 0.0)

    async def click(self, uuid: str, x: int, y: int, **kwargs: Any) -> None:
        self._record("click", uuid, x, y, **kwargs)

    async def press(self, uuid: str, chords: list[str], **kwargs: Any) -> int:
        self._record("press", uuid, list(chords), **kwargs)
        return 0

    async def type_keys(self, uuid: str, text: str, **kwargs: Any) -> int:
        self._record("type", uuid, text, **kwargs)
        return len(text)

    async def wait_until_settled(self, uuid: str, **kwargs: Any) -> bool:
        self._record("settle", uuid, **kwargs)
        return True

    def named(self, name: str) -> list[tuple[tuple, dict]]:
        return [(args, kwargs) for n, args, kwargs in self.calls if n == name]

    @property
    def names(self) -> list[str]:
        return [name for name, _, _ in self.calls]


class FakeGuest:
    def __init__(self, family: str = "linux") -> None:
        self.family = family
        self.vms = SimpleNamespace(os_family=self._family)
        self.sessions: list[Any] = [session()]
        self.shell_result = exec_result("unlocked")
        self.exec_result = exec_result("unknown")
        self.shell_calls: list[tuple[str, dict]] = []
        self.exec_calls: list[tuple[list[str], dict]] = []
        self.session_calls: list[dict] = []
        self.error: Exception | None = None

    async def _family(self, uuid: str) -> str:
        return self.family

    async def session(self, uuid: str, **kwargs: Any) -> Any:
        self.session_calls.append(kwargs)
        if self.error:
            raise self.error
        return self.sessions.pop(0) if len(self.sessions) > 1 else self.sessions[0]

    async def run_shell(self, uuid: str, script: str, **kwargs: Any) -> GuestExecResult:
        self.shell_calls.append((script, kwargs))
        if self.error:
            raise self.error
        return self.shell_result

    async def execute(self, uuid: str, command: list[str], **kwargs: Any) -> GuestExecResult:
        self.exec_calls.append((command, kwargs))
        if self.error:
            raise self.error
        return self.exec_result


class SignInTestCase(unittest.IsolatedAsyncioTestCase):
    family = "linux"

    def setUp(self) -> None:
        self.computer = FakeComputer()
        self.guest = FakeGuest(self.family)
        self.service = SignInService(self.computer, self.guest)  # type: ignore[arg-type]
        self.sleeps: list[float] = []
        real_sleep = asyncio.sleep

        async def fast_sleep(delay: float, *args: Any, **kwargs: Any) -> None:
            self.sleeps.append(delay)
            await real_sleep(0)

        for patcher in (
            mock.patch("parallels_mcp.signin.asyncio.sleep", new=fast_sleep),
            mock.patch.object(secrets, "get_password", new=mock.AsyncMock(return_value=("dev", PASSWORD))),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ocr = self.patch_ocr(lines("Password"))

    def patch_ocr(self, *answers: Any) -> mock.AsyncMock:
        """Each screen check gets the next answer (a list of TextBox, or an exception); the last repeats."""

        queue = list(answers)

        async def recognize(image: bytes, **kwargs: Any) -> list[TextBox]:
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(answer, BaseException):
                raise answer
            return answer

        mocked = mock.AsyncMock(side_effect=recognize)
        patcher = mock.patch("parallels_mcp.ocr.recognize_text", new=mocked)
        patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    def script_states(self, *states: str) -> mock.AsyncMock:
        """Replace the guest's own opinion of the screen with a fixed sequence (the last repeats)."""

        queue = list(states)

        async def state(uuid: str, family: str) -> str:
            return queue.pop(0) if len(queue) > 1 else queue[0]

        mocked = mock.AsyncMock(side_effect=state)
        patcher = mock.patch.object(self.service, "state", new=mocked)
        patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    def typed(self) -> list[str]:
        return [args[1] for args, _ in self.computer.named("type")]


# ================================================================================================
# What the guest says about its own state
# ================================================================================================


class LinuxStateTests(SignInTestCase):
    async def test_no_desktop_account_is_unknown(self) -> None:
        self.guest.sessions = [None]
        self.assertEqual(await self.service.state(UUID, "linux"), "unknown")

    async def test_an_account_without_a_session_is_the_greeter(self) -> None:
        self.guest.sessions = [session(signed_in=False)]
        self.assertEqual(await self.service.state(UUID, "linux"), "greeter")

    async def test_a_signed_in_locked_session_is_locked(self) -> None:
        self.guest.sessions = [session(locked=True)]
        self.assertEqual(await self.service.state(UUID, "linux"), "locked")

    async def test_a_signed_in_unlocked_session_is_unlocked(self) -> None:
        self.guest.sessions = [session(locked=False)]
        self.assertEqual(await self.service.state(UUID, "linux"), "unlocked")

    async def test_the_session_is_looked_up_afresh(self) -> None:
        await self.service.state(UUID, "linux")
        self.assertEqual(self.guest.session_calls, [{"fresh": True}])

    async def test_failures_are_unknown_not_errors(self) -> None:
        self.guest.error = RuntimeError("Parallels Tools is not running")
        self.assertEqual(await self.service.state(UUID, "linux"), "unknown")


class WindowsStateTests(SignInTestCase):
    family = "windows"

    async def test_the_guests_answer_is_used_when_it_is_one_of_the_three_states(self) -> None:
        for answer in ("locked", "unlocked", "greeter"):
            with self.subTest(answer=answer):
                self.guest.shell_result = exec_result(f"  {answer}\r\n".strip())
                self.assertEqual(await self.service.state(UUID, "windows"), answer)

    async def test_the_last_line_of_output_is_the_answer(self) -> None:
        self.guest.shell_result = exec_result("WARNING: something chatty\nlocked")
        self.assertEqual(await self.service.state(UUID, "windows"), "locked")

    async def test_it_asks_powershell_about_the_user_and_the_logon_screen_as_admin(self) -> None:
        await self.service.state(UUID, "windows")
        ((script, kwargs),) = self.guest.shell_calls
        self.assertEqual(script, WINDOWS_STATE)
        self.assertIn("LogonUI", script)
        self.assertIn("Win32_ComputerSystem", script)
        self.assertTrue(kwargs["admin"])
        self.assertEqual(kwargs["timeout"], 20)

    async def test_anything_else_is_unknown(self) -> None:
        for result in (exec_result("maybe"), exec_result(""), exec_result("locked", returncode=1), exec_result("   \n  ")):
            with self.subTest(result=result.stdout, code=result.returncode):
                self.guest.shell_result = result
                self.assertEqual(await self.service.state(UUID, "windows"), "unknown")

    async def test_failures_are_unknown(self) -> None:
        self.guest.error = RuntimeError("no tools")
        self.assertEqual(await self.service.state(UUID, "windows"), "unknown")


class MacosStateTests(SignInTestCase):
    family = "macos"

    async def test_the_guests_answer_is_used_when_it_is_one_of_the_three_states(self) -> None:
        for answer in ("locked", "unlocked", "greeter"):
            with self.subTest(answer=answer):
                self.guest.exec_result = exec_result(answer)
                self.assertEqual(await self.service.state(UUID, "macos"), answer)

    async def test_it_asks_the_console_owner_and_ioreg_as_admin(self) -> None:
        await self.service.state(UUID, "macos")
        ((command, kwargs),) = self.guest.exec_calls
        self.assertEqual(command, ["/bin/sh", "-c", MACOS_STATE])
        self.assertIn("/dev/console", MACOS_STATE)
        self.assertIn("CGSSessionScreenIsLocked", MACOS_STATE)
        self.assertTrue(kwargs["admin"])
        self.assertEqual(kwargs["timeout"], 20)

    async def test_anything_else_is_unknown(self) -> None:
        for result in (exec_result("unknown"), exec_result(""), exec_result("true"), exec_result("locked", returncode=1)):
            with self.subTest(stdout=result.stdout, code=result.returncode):
                self.guest.exec_result = result
                self.assertEqual(await self.service.state(UUID, "macos"), "unknown")

    async def test_failures_are_unknown(self) -> None:
        self.guest.error = RuntimeError("boom")
        self.assertEqual(await self.service.state(UUID, "macos"), "unknown")


class OtherStateTests(SignInTestCase):
    async def test_unsupported_families_are_unknown_without_asking_the_guest(self) -> None:
        for family in ("other", "", "solaris"):
            with self.subTest(family=family):
                self.assertEqual(await self.service.state(UUID, family), "unknown")
        self.assertEqual((self.guest.shell_calls, self.guest.exec_calls, self.guest.session_calls), ([], [], []))


# ================================================================================================
# Finding a password prompt on screen
# ================================================================================================


class PasswordPromptTests(SignInTestCase):
    async def visible(self, *texts: str) -> bool:
        self.patch_ocr(lines(*texts))
        return await self.service._password_prompt_visible(UUID)

    async def test_the_screen_is_read_at_full_resolution_with_accurate_ocr(self) -> None:
        ocr = self.patch_ocr(lines("Password"))
        await self.service._password_prompt_visible(UUID)
        ((_, kwargs),) = self.computer.named("screenshot")
        self.assertEqual(kwargs["max_size"], (10000, 10000))
        self.assertEqual(ocr.await_args.args[0], b"fake-png-bytes")
        self.assertTrue(ocr.await_args.kwargs["accurate"])

    async def test_login_prompts_in_many_languages_are_recognised(self) -> None:
        for prompt in ("Password", "Enter your password", "PASSWORD", "Passwort", "Kennwort", "Mot de passe", "Contrase\u00f1a",
                       "Senha", "Wachtwoord", "Passcode", "Enter PIN", "Enter your PIN code"):
            with self.subTest(prompt=prompt):
                self.assertTrue(await self.visible(prompt))

    async def test_the_word_may_be_anywhere_among_other_text(self) -> None:
        self.assertTrue(await self.visible("dev", "Ubuntu 24.04", "Password", "Cancel"))

    async def test_look_alike_digits_in_placeholder_text_are_tolerated(self) -> None:
        for misread in ("Pa55word", "Passw0rd", "P4ssword", "Pas5w0rd", "PASSW0RD", "P4SSW0RD"):
            with self.subTest(misread=misread):
                self.assertTrue(await self.visible(misread))

    async def test_screens_without_a_prompt_are_not_login_screens(self) -> None:
        for texts in (("Welcome",), ("Files", "Documents", "Downloads"), ("Install Ubuntu", "Continue"), ("dev",), ()):
            with self.subTest(texts=texts):
                self.assertFalse(await self.visible(*texts))

    async def test_ordinary_words_that_merely_contain_pin_are_not_a_prompt(self) -> None:
        # The short word "pin" is only matched as a whole word, so "Typing" or "Shopping" no longer count as a login screen.
        for texts in (("Typing speed",), ("Shopping list",), ("Mapping tools",), ("Pinterest",), ("Opinion",), ("Spinning up the VM",),
                      ("Pink", "Pine", "Spine"), ("Update pinned tabs",)):
            with self.subTest(texts=texts):
                self.assertFalse(await self.visible(*texts))

    async def test_plurals_and_longer_words_are_not_a_prompt(self) -> None:
        for texts in (("Passwords and keys",), ("Forgotten passwords",), ("Passwordless sign-in",)):
            with self.subTest(texts=texts):
                self.assertFalse(await self.visible(*texts))

    async def test_without_ocr_nothing_counts_as_a_prompt(self) -> None:
        for error in (OcrUnavailableError("no Vision"), OcrTimeoutError("too slow")):
            with self.subTest(error=type(error).__name__):
                self.patch_ocr(error)
                self.assertFalse(await self.service._password_prompt_visible(UUID))

    async def test_other_ocr_errors_are_not_swallowed(self) -> None:
        self.patch_ocr(RuntimeError("unexpected"))
        with self.assertRaisesRegex(RuntimeError, "unexpected"):
            await self.service._password_prompt_visible(UUID)

    async def test_a_failed_screenshot_is_not_swallowed(self) -> None:
        async def boom(uuid: str, **kwargs: Any) -> Shot:
            raise RuntimeError("no display")

        self.computer.screenshot = boom  # type: ignore[method-assign]
        with self.assertRaisesRegex(RuntimeError, "no display"):
            await self.service._password_prompt_visible(UUID)

    def test_the_pattern_is_case_insensitive_and_whole_word(self) -> None:
        for matching in ("password", "PASSWORD", "Enter Password:", "pin", "PIN", "Enter PIN", "a PIN b", "(pin)", "pin:"):
            with self.subTest(matching=matching):
                self.assertTrue(PASSWORD_PROMPT.search(matching))
        for other in ("typing", "pinned", "spin", "passwords", "mypassword", "pinpoint"):
            with self.subTest(other=other):
                self.assertFalse(PASSWORD_PROMPT.search(other))


# ================================================================================================
# The sign-in flow
# ================================================================================================


class RefusalTests(SignInTestCase):
    async def test_no_stored_password_is_refused_with_the_command_to_set_one(self) -> None:
        secrets.get_password.return_value = None
        with self.assertRaises(SignInError) as caught:
            await self.service.sign_in(UUID)
        self.assertIn("No sign-in password is stored", str(caught.exception))
        self.assertIn(f"vmbridge password set {UUID}", str(caught.exception))
        self.assertEqual(self.computer.calls, [], "nothing at all is done to the VM")

    async def test_a_password_that_cannot_be_typed_is_refused_before_touching_the_vm(self) -> None:
        secrets.get_password.return_value = ("dev", "caf\u00e9-\u65e5\u672c")
        with self.assertRaises(SignInError) as caught:
            await self.service.sign_in(UUID)
        self.assertIn("cannot be typed", str(caught.exception))
        self.assertNotIn("caf\u00e9", str(caught.exception), "the password never appears in an error")
        self.assertEqual(self.computer.calls, [])

    async def test_a_screen_without_a_password_prompt_gets_nothing_typed(self) -> None:
        self.script_states("locked")
        self.patch_ocr(lines("Welcome back", "dev"))
        with self.assertRaises(SignInError) as caught:
            await self.service.sign_in(UUID)
        self.assertIn("No password prompt is visible, so nothing was typed", str(caught.exception))
        self.assertNotIn(PASSWORD, str(caught.exception))
        self.assertEqual(self.computer.named("type"), [])

    async def test_without_ocr_nothing_is_ever_typed(self) -> None:
        self.script_states("locked")
        self.patch_ocr(OcrUnavailableError("Vision is not available"))
        with self.assertRaisesRegex(SignInError, "nothing was typed"):
            await self.service.sign_in(UUID)
        self.assertEqual(self.computer.named("type"), [])

    async def test_a_refusal_never_presses_return(self) -> None:
        self.script_states("locked")
        self.patch_ocr(lines("Welcome"))
        with self.assertRaises(SignInError):
            await self.service.sign_in(UUID)
        self.assertNotIn(["Return"], [args[1] for args, _ in self.computer.named("press")])

    async def test_the_refusal_hints_at_what_to_do(self) -> None:
        self.script_states("locked")
        self.patch_ocr(lines("Welcome"))
        with self.assertRaisesRegex(SignInError, "Take a screenshot"):
            await self.service.sign_in(UUID)


class UnknownStateTests(SignInTestCase):
    """Without Parallels Tools the guest cannot say where it is, so the agent has to confirm the screen first."""

    async def test_an_unknown_state_is_refused_before_touching_the_vm(self) -> None:
        self.script_states("unknown")
        with self.assertRaises(SignInError) as caught:
            await self.service.sign_in(UUID)
        message = str(caught.exception)
        self.assertIn("cannot report whether it is at a login or lock screen", message)
        self.assertIn("nothing was typed", message)
        self.assertIn("confirmed_login_screen=true", message)
        self.assertEqual(self.computer.calls, [], "not even a click or a screenshot")

    async def test_the_refusal_is_the_default_for_every_family(self) -> None:
        for family in ("linux", "windows", "macos"):
            with self.subTest(family=family):
                self.guest.family = family
                self.script_states("unknown")
                with self.assertRaisesRegex(SignInError, "confirmed_login_screen"):
                    await self.service.sign_in(UUID)
                self.assertEqual(self.computer.calls, [])

    async def test_once_the_agent_has_confirmed_the_screen_the_flow_goes_on(self) -> None:
        self.script_states("unknown")
        result = await self.service.sign_in(UUID, confirmed_login_screen=True)
        self.assertEqual(self.typed(), [PASSWORD])
        self.assertEqual(result, {"user": "dev", "submitted": True, "signed_in": None,
                                  "message": "Password typed. Take a screenshot to confirm the desktop appeared."})

    async def test_confirmation_does_not_skip_the_on_screen_check(self) -> None:
        self.script_states("unknown")
        self.patch_ocr(lines("Welcome back"))
        with self.assertRaisesRegex(SignInError, "No password prompt is visible"):
            await self.service.sign_in(UUID, confirmed_login_screen=True)
        self.assertEqual(self.computer.named("type"), [])

    async def test_an_unconfirmed_unknown_state_is_not_verified_afterwards(self) -> None:
        self.script_states("unknown")
        await self.service.sign_in(UUID, confirmed_login_screen=True)
        self.assertEqual(self.sleeps.count(1.0), 0, "there is nothing to poll when the guest cannot answer")

    async def test_unknown_linux_screens_get_no_return_nudge(self) -> None:
        self.script_states("unknown")
        self.patch_ocr(lines("dev"))
        with self.assertRaises(SignInError):
            await self.service.sign_in(UUID, confirmed_login_screen=True)
        self.assertEqual(self.computer.named("press"), [])
        self.assertEqual(self.computer.named("click"), [])

    async def test_confirmation_changes_nothing_when_the_guest_can_answer(self) -> None:
        self.script_states("unlocked")
        result = await self.service.sign_in(UUID, confirmed_login_screen=True)
        self.assertEqual((result["submitted"], result["signed_in"]), (False, True))
        self.assertEqual(self.computer.calls, [])


class AlreadyUnlockedTests(SignInTestCase):
    async def test_an_unlocked_guest_is_left_alone(self) -> None:
        self.script_states("unlocked")
        result = await self.service.sign_in(UUID)
        self.assertEqual(
            result,
            {"user": "dev", "submitted": False, "signed_in": True, "message": "Already signed in and unlocked; nothing was typed."},
        )
        self.assertEqual(self.computer.calls, [], "no click, no screenshot, no typing")
        self.assertEqual(self.sleeps, [])

    async def test_the_guests_own_session_data_decides_on_linux(self) -> None:
        self.guest.sessions = [session(signed_in=True, locked=False)]
        result = await self.service.sign_in(UUID)
        self.assertTrue(result["signed_in"])
        self.assertEqual(self.typed(), [])

    async def test_windows_and_macos_guests_that_report_unlocked_are_left_alone(self) -> None:
        for family, attribute in (("windows", "shell_result"), ("macos", "exec_result")):
            with self.subTest(family=family):
                self.guest.family = family
                setattr(self.guest, attribute, exec_result("unlocked"))
                result = await self.service.sign_in(UUID)
                self.assertEqual((result["submitted"], result["signed_in"]), (False, True))
                self.assertEqual(self.typed(), [])

    async def test_an_empty_user_name_is_reported_as_none(self) -> None:
        secrets.get_password.return_value = ("", PASSWORD)
        self.script_states("unlocked")
        self.assertIsNone((await self.service.sign_in(UUID))["user"])

    async def test_the_stored_password_is_checked_even_when_already_unlocked(self) -> None:
        self.script_states("unlocked")
        secrets.get_password.return_value = None
        with self.assertRaises(SignInError):
            await self.service.sign_in(UUID)


class TypingFlowTests(SignInTestCase):
    async def test_a_login_screen_gets_the_password_typed_and_submitted(self) -> None:
        self.script_states("locked", "unlocked")
        result = await self.service.sign_in(UUID)
        self.assertEqual(self.typed(), [PASSWORD])
        self.assertEqual(result, {"user": "dev", "submitted": True, "signed_in": True, "message": "Signed in."})

    async def test_a_locked_linux_desktop_is_woken_with_a_click_then_checked_then_typed_into(self) -> None:
        self.script_states("locked", "unlocked")
        await self.service.sign_in(UUID)
        names = self.computer.names
        self.assertEqual(names, ["geometry", "click", "screenshot", "type", "press", "settle"])
        self.assertLess(names.index("screenshot"), names.index("type"), "the screen is checked before anything is typed")

    async def test_the_click_lands_near_the_bottom_centre(self) -> None:
        self.script_states("locked", "unlocked")
        await self.service.sign_in(UUID)
        ((args, _),) = self.computer.named("click")
        self.assertEqual(args, (UUID, 960, 1004))

    async def test_the_click_position_follows_the_screen_size(self) -> None:
        for (w, h), expected in (((1366, 768), (683, 714)), ((2560, 1600), (1280, 1488)), ((800, 600), (400, 558))):
            with self.subTest(size=(w, h)):
                self.computer = FakeComputer(w, h)
                self.service = SignInService(self.computer, self.guest)  # type: ignore[arg-type]
                self.script_states("locked", "unlocked")
                await self.service.sign_in(UUID)
                self.assertEqual(self.computer.named("click")[0][0][1:], expected)

    async def test_it_waits_for_the_screen_to_react_after_the_click(self) -> None:
        self.script_states("locked", "unlocked")
        await self.service.sign_in(UUID)
        self.assertEqual(self.sleeps[0], 1.2)

    async def test_a_windows_lock_screen_is_lifted_with_the_ctrl_key_not_a_click(self) -> None:
        self.guest.family = "windows"
        for before in ("locked", "greeter"):
            with self.subTest(before=before):
                self.computer.calls.clear()
                self.script_states(before, "unlocked")
                await self.service.sign_in(UUID)
                self.assertEqual(self.computer.names, ["press", "screenshot", "type", "press", "settle"])
                self.assertEqual([args[1] for args, _ in self.computer.named("press")], [["ctrl"], ["Return"]])
                self.assertEqual(self.computer.named("click"), [])

    async def test_a_macos_lock_screen_needs_no_wake_up_step(self) -> None:
        self.guest.family = "macos"
        self.script_states("locked", "unlocked")
        await self.service.sign_in(UUID)
        self.assertEqual(self.computer.names, ["screenshot", "type", "press", "settle"])

    async def test_the_password_is_typed_slowly_enough_for_login_screens(self) -> None:
        self.script_states("locked", "unlocked")
        await self.service.sign_in(UUID)
        ((_, kwargs),) = self.computer.named("type")
        self.assertEqual(kwargs["delay_ms"], 18)

    async def test_submit_false_types_without_pressing_return(self) -> None:
        self.script_states("locked", "locked")
        result = await self.service.sign_in(UUID, submit=False)
        self.assertEqual(self.computer.named("press"), [])
        self.assertFalse(result["submitted"])
        self.assertEqual(self.typed(), [PASSWORD])

    async def test_return_submits_by_default(self) -> None:
        self.script_states("locked", "unlocked")
        await self.service.sign_in(UUID)
        self.assertEqual([args[1] for args, _ in self.computer.named("press")], [["Return"]])

    async def test_the_screen_gets_time_to_settle_afterwards(self) -> None:
        self.script_states("locked", "unlocked")
        await self.service.sign_in(UUID)
        ((_, kwargs),) = self.computer.named("settle")
        self.assertEqual(kwargs["timeout_s"], 4.0)

    async def test_the_password_never_appears_in_the_result(self) -> None:
        self.script_states("locked", "unlocked")
        result = await self.service.sign_in(UUID)
        self.assertNotIn(PASSWORD, repr(result))

    async def test_a_special_character_password_is_typed_exactly(self) -> None:
        tricky = "P@ss w0rd!#$%^&*()_+{}|:\"<>?~`-=[]\\;',./"
        secrets.get_password.return_value = ("dev", tricky)
        self.script_states("locked", "unlocked")
        await self.service.sign_in(UUID)
        self.assertEqual(self.typed(), [tricky])


class GreeterTests(SignInTestCase):
    """On a Linux login screen that lists users, Return opens the highlighted user's password prompt."""

    async def test_return_is_pressed_when_no_password_prompt_is_visible_yet(self) -> None:
        self.script_states("greeter", "unlocked")
        self.patch_ocr(lines("dev", "Not listed?"), lines("Password"))
        result = await self.service.sign_in(UUID)
        presses = [args[1] for args, _ in self.computer.named("press")]
        self.assertEqual(presses, [["shift"], ["Return"], ["Return"]], "wake, once to open the prompt, once to submit")
        self.assertEqual(self.computer.names, ["press", "screenshot", "press", "screenshot", "type", "press", "settle"])
        self.assertEqual(self.typed(), [PASSWORD])
        self.assertTrue(result["signed_in"])
        self.assertEqual(self.sleeps[:2], [0.9, 1.2])

    async def test_no_click_is_needed_on_a_greeter(self) -> None:
        self.script_states("greeter", "unlocked")
        await self.service.sign_in(UUID)
        self.assertEqual(self.computer.named("click"), [])

    async def test_if_it_still_is_not_a_password_prompt_nothing_is_typed(self) -> None:
        self.script_states("greeter")
        self.patch_ocr(lines("dev", "Not listed?"))
        with self.assertRaisesRegex(SignInError, "nothing was typed"):
            await self.service.sign_in(UUID)
        self.assertEqual(self.typed(), [])
        self.assertEqual([args[1] for args, _ in self.computer.named("press")], [["shift"], ["Return"], ["Escape"], ["Return"]])

    async def test_greeter_retry_succeeds_when_prompt_appears(self) -> None:
        self.script_states("greeter", "unlocked")
        # First check (greeter): not visible.
        # Second check (after Return): not visible.
        # Third check (after Escape + Return retry): visible.
        self.patch_ocr(lines("dev"), lines("dev"), lines("Password"))
        result = await self.service.sign_in(UUID)
        self.assertTrue(result["signed_in"])
        self.assertEqual(self.typed(), [PASSWORD])
        self.assertEqual([args[1] for args, _ in self.computer.named("press")], [["shift"], ["Return"], ["Escape"], ["Return"], ["Return"]])

    async def test_a_visible_prompt_needs_no_extra_return(self) -> None:
        self.script_states("greeter", "unlocked")
        self.patch_ocr(lines("Password"))
        await self.service.sign_in(UUID)
        self.assertEqual([args[1] for args, _ in self.computer.named("press")], [["shift"], ["Return"]], "the wake key, then only the submit")

    async def test_a_locked_session_does_not_get_the_return_nudge(self) -> None:
        self.script_states("locked")
        self.patch_ocr(lines("dev"))
        with self.assertRaises(SignInError):
            await self.service.sign_in(UUID)
        self.assertEqual(self.computer.named("press"), [])

    async def test_other_families_do_not_get_the_return_nudge(self) -> None:
        for family in ("windows", "macos"):
            with self.subTest(family=family):
                self.guest.family = family
                self.computer.calls.clear()
                self.script_states("greeter")
                self.patch_ocr(lines("dev"))
                with self.assertRaises(SignInError):
                    await self.service.sign_in(UUID)
                self.assertNotIn(["Return"], [args[1] for args, _ in self.computer.named("press")])


class VerificationTests(SignInTestCase):
    async def test_it_polls_until_the_guest_reports_unlocked(self) -> None:
        self.script_states("locked", "locked", "locked", "greeter", "unlocked")
        result = await self.service.sign_in(UUID)
        self.assertTrue(result["signed_in"])
        self.assertEqual(self.sleeps.count(1.0), 3, "one second between the checks that still show the lock screen")

    async def test_a_screen_that_never_unlocks_reports_the_likely_wrong_password(self) -> None:
        self.script_states("locked")
        result = await self.service.sign_in(UUID)
        self.assertIs(result["signed_in"], False)
        self.assertTrue(result["submitted"])
        self.assertIn("still shows its login or lock screen", result["message"])
        self.assertIn("stored password may be wrong", result["message"])
        self.assertEqual(self.sleeps.count(1.0), 10, "gives up after ten checks")
        self.assertNotIn(PASSWORD, result["message"])

    async def test_a_guest_that_stops_answering_is_not_a_success(self) -> None:
        self.script_states("locked", "unknown")
        result = await self.service.sign_in(UUID)
        self.assertIs(result["signed_in"], False, "unknown is not unlocked: the poll runs out")
        self.assertEqual(self.sleeps.count(1.0), 10)

    async def test_the_success_message_is_short(self) -> None:
        self.script_states("locked", "unlocked")
        self.assertEqual((await self.service.sign_in(UUID))["message"], "Signed in.")

    async def test_every_family_is_verified_when_the_guest_could_report_its_state(self) -> None:
        for family in ("linux", "windows", "macos"):
            with self.subTest(family=family):
                self.guest.family = family
                self.script_states("locked", "unlocked")
                self.assertTrue((await self.service.sign_in(UUID))["signed_in"])


class EndToEndWithRealStateTests(SignInTestCase):
    """The flow with the real ``state()`` talking to fake guests, no scripted shortcuts."""

    async def test_a_locked_linux_desktop_is_unlocked(self) -> None:
        self.guest.sessions = [session(locked=True), session(locked=True), session(locked=False)]
        result = await self.service.sign_in(UUID)
        self.assertTrue(result["signed_in"])
        self.assertEqual(self.typed(), [PASSWORD])
        self.assertEqual(len(self.guest.session_calls), 3)

    async def test_an_unlocked_linux_desktop_is_not_touched(self) -> None:
        self.guest.sessions = [session(locked=False)]
        result = await self.service.sign_in(UUID)
        self.assertEqual((result["submitted"], result["signed_in"]), (False, True))
        self.assertEqual(self.computer.calls, [])

    async def test_a_linux_guest_without_tools_needs_the_agents_confirmation(self) -> None:
        self.guest.sessions = [None]
        with self.assertRaisesRegex(SignInError, "confirmed_login_screen"):
            await self.service.sign_in(UUID)
        self.assertEqual(self.computer.calls, [])

    async def test_a_windows_login_screen_is_unlocked(self) -> None:
        self.guest.family = "windows"
        self.guest.shell_result = exec_result("locked")
        results = [exec_result("locked"), exec_result("locked"), exec_result("unlocked")]

        async def run_shell(uuid: str, script: str, **kwargs: Any) -> GuestExecResult:
            self.guest.shell_calls.append((script, kwargs))
            return results.pop(0) if len(results) > 1 else results[0]

        self.guest.run_shell = run_shell  # type: ignore[method-assign]
        result = await self.service.sign_in(UUID)
        self.assertTrue(result["signed_in"])
        self.assertEqual(self.typed(), [PASSWORD])
        self.assertEqual(len(self.guest.shell_calls), 3)

    async def test_a_macos_lock_screen_is_unlocked(self) -> None:
        self.guest.family = "macos"
        results = [exec_result("locked"), exec_result("locked"), exec_result("unlocked")]

        async def execute(uuid: str, command: list[str], **kwargs: Any) -> GuestExecResult:
            self.guest.exec_calls.append((command, kwargs))
            return results.pop(0) if len(results) > 1 else results[0]

        self.guest.execute = execute  # type: ignore[method-assign]
        result = await self.service.sign_in(UUID)
        self.assertTrue(result["signed_in"])
        self.assertEqual(self.typed(), [PASSWORD])


class IsolationSignInTests(SignInTestCase):
    """Isolation wording outranks the Tools-missing sign-in hint."""

    def _status(self, home: str):
        async def status(_uuid: str) -> SimpleNamespace:
            return SimpleNamespace(home_path=home, status="running", os="linux")

        self.guest.vms.status = status

    async def test_state_reraises_isolated_and_unverified(self) -> None:
        for family in ("linux", "windows", "macos"):
            for message in (ISOLATED_MESSAGE, ISOLATION_UNVERIFIED_MESSAGE):
                with self.subTest(family=family, message=message[:24]):
                    self.guest.error = RuntimeError(message)
                    with self.assertRaises(RuntimeError) as caught:
                        await self.service.state(UUID, family)
                    self.assertIs(caught.exception, self.guest.error)
                    self.assertNotIsInstance(caught.exception, SignInError)

    async def test_sign_in_reraises_isolated_and_unverified(self) -> None:
        for family in ("linux", "windows", "macos"):
            for message in (ISOLATED_MESSAGE, ISOLATION_UNVERIFIED_MESSAGE):
                with self.subTest(family=family, message=message[:24]):
                    self.guest.family = family
                    self.guest.error = RuntimeError(message)
                    with self.assertRaises(RuntimeError) as caught:
                        await self.service.sign_in(UUID)
                    self.assertEqual(str(caught.exception), message)
                    self.assertNotIn("Parallels Tools missing", str(caught.exception))
                    self.assertNotIsInstance(caught.exception, SignInError)
                    self.assertEqual(self.computer.calls, [])

    async def test_unknown_state_reports_isolated_when_config_is_isolated(self) -> None:
        self._status(make_vm_home(isolated=1))
        self.guest.error = RuntimeError("Parallels Tools is not running")
        with self.assertRaises(RuntimeError) as caught:
            await self.service.sign_in(UUID)
        self.assertEqual(str(caught.exception), ISOLATED_MESSAGE)
        self.assertNotIn("Parallels Tools missing", str(caught.exception))
        self.assertEqual(self.computer.calls, [])

    async def test_unknown_state_reports_unverified_when_config_cannot_be_read(self) -> None:
        self._status(make_vm_home(isolated=0))
        self.guest.error = RuntimeError("Parallels Tools is not running")
        real = Path.read_text

        def read(path: Path, *args: Any, **kwargs: Any) -> str:
            if path.name == "config.pvs":
                raise OSError("Permission denied")
            return real(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", read):
            with self.assertRaises(RuntimeError) as caught:
                await self.service.sign_in(UUID)
        self.assertEqual(str(caught.exception), ISOLATION_UNVERIFIED_MESSAGE)
        self.assertNotIn("Parallels Tools missing", str(caught.exception))
        self.assertEqual(self.computer.calls, [])

    async def test_unknown_state_keeps_tools_wording_when_isolation_is_off(self) -> None:
        self._status(make_vm_home(isolated=0))
        self.guest.error = RuntimeError("Parallels Tools is not running")
        with self.assertRaises(SignInError) as caught:
            await self.service.sign_in(UUID)
        self.assertIn("Parallels Tools missing or not answering", str(caught.exception))
        self.assertNotIn(ISOLATED_MESSAGE, str(caught.exception))
        self.assertNotIn(ISOLATION_UNVERIFIED_MESSAGE, str(caught.exception))
        self.assertEqual(self.computer.calls, [])


if __name__ == "__main__":
    unittest.main()
