"""vm_send_keys: which items are pressed as keys and which are typed as text.

The classifier (``is_key``) is nested inside the tool, so it is tested through the tool itself: the decorated
coroutine is called directly with a fake context, and ``server.S`` (the shared services) is swapped for a namespace
holding only a fake gate and a fake computer.  Nothing else can be reached, so a new dependency in the tool fails
loudly here instead of touching a real VM.
"""

import atexit
import contextlib
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-sendkeys-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
# Safety net: if anything here ever ran `security` by accident it would hit this missing file, not the login keychain.
os.environ.setdefault("PARALLELS_MCP_KEYCHAIN", os.path.join(_HOME, "never-created.keychain-db"))
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import server  # noqa: E402
from parallels_mcp.computer import ComputerError, ComputerService  # noqa: E402
from parallels_mcp.gate import Gate, Target  # noqa: E402
from parallels_mcp.policy import MAC, AgentControlError  # noqa: E402

UUID = "11111111-1111-1111-1111-111111111111"
VM_NAME = "Ubuntu Dev"

# Items the tool must press: key names (any spelling keys.py knows) and chords whose leading parts are modifiers.
PRESSED = ["enter", "Return", "Tab", "F5", "win+r", "ctrl+shift+t", "ctrl++", "cmd+space", "alt+F4", "page_down"]
# Items the tool must type: prose, code, and "chords" whose leading parts are not all modifiers.
TYPED = ["1+1", "a+", "hello", "c+d", "hello world", "a"]


def forbid_real_processes(testcase: unittest.TestCase) -> None:
    """Safety net: starting any real process (prlctl, prlsrvctl, osascript, security, ...) fails the test loudly."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"a test started a real process: {args[:1]!r}")

    for target in ("subprocess.run", "subprocess.Popen", "asyncio.create_subprocess_exec", "asyncio.create_subprocess_shell", "os.system"):
        patcher = mock.patch(target, side_effect=refuse)
        patcher.start()
        testcase.addCleanup(patcher.stop)


class SendKeysTestCase(unittest.IsolatedAsyncioTestCase):
    """Runs ``vm_send_keys`` against a gate and a computer that only write down what they were asked to do."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="pmcp-test-sendkeys-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": os.path.join(self.tmp, "state"), "PARALLELS_MCP_NO_ELICIT": "1"})
        env.start()
        self.addCleanup(env.stop)
        forbid_real_processes(self)

        self.ctx = SimpleNamespace(name="fake-context")
        self.target = Target(uuid=UUID, name=VM_NAME, scope=MAC, client="test")
        self.events: list[tuple] = []  # everything the tool did, in order: the gate's and the computer's calls
        self.press_errors: dict[str, Exception] = {}  # item -> what computer.press raises when asked to press it
        self.target_error: Exception | None = None  # what gate.target raises (a refusal), if anything

        # Specced on the real classes: a call with a signature the real gate/computer would refuse fails here too.
        self.gate = mock.create_autospec(Gate, instance=True)
        self.gate.target.side_effect = self._target
        self.gate.audit.side_effect = self._audit
        self.computer = mock.create_autospec(ComputerService, instance=True)
        self.computer.press.side_effect = self._press
        self.computer.type_keys.side_effect = self._type_keys

        patcher = mock.patch.object(server, "S", SimpleNamespace(gate=self.gate, computer=self.computer))
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- the fakes ------------------------------------------------------------------------------

    async def _target(self, ctx: Any, vm: Any, capability: str, **kwargs: Any) -> Target:
        self.events.append(("target", ctx, vm, capability))
        if self.target_error:
            raise self.target_error
        return self.target

    @contextlib.asynccontextmanager
    async def _audit(self, target: Target, action: str, summary: str, **kwargs: Any):
        self.events.append(("audit", target, action, summary))
        try:
            yield
        except Exception as exc:
            self.events.append(("audit failed", type(exc).__name__))
            raise
        self.events.append(("audit done",))

    async def _press(self, uuid: str, chords: Any, **kwargs: Any) -> int:
        self.events.append(("press", uuid, list(chords), kwargs))
        for chord in chords:
            if chord in self.press_errors:
                raise self.press_errors[chord]
        return 2

    async def _type_keys(self, uuid: str, text: str, **kwargs: Any) -> int:
        self.events.append(("type", uuid, text, kwargs))
        return len(text)

    # -- helpers ----------------------------------------------------------------------------------

    async def send(self, keys: Any, **kwargs: Any) -> Any:
        return await server.vm_send_keys(self.ctx, keys, **kwargs)

    def sent(self) -> list[tuple[str, str]]:
        """What reached the computer, as ``("press"|"type", item)`` pairs in order."""

        out = []
        for event in self.events:
            if event[0] == "press":
                self.assertEqual(len(event[2]), 1, "each item is pressed on its own")
                out.append(("press", event[2][0]))
            elif event[0] == "type":
                out.append(("type", event[2]))
        return out

    async def how_is_it_sent(self, item: str) -> str:
        """``"press"`` or ``"type"``: what the tool does with one item (and nothing else may happen)."""

        self.events.clear()
        await self.send(item)
        sent = self.sent()
        self.assertEqual(len(sent), 1, f"{item!r} must reach the computer exactly once: {sent}")
        self.assertEqual(sent[0][1], item, "the item goes through untouched")
        return sent[0][0]


# ================================================================================================
# The key-versus-text decision
# ================================================================================================


class KeyOrTextTests(SendKeysTestCase):
    async def test_key_names_and_modifier_chords_are_pressed(self) -> None:
        for item in PRESSED:
            with self.subTest(item=item):
                self.assertEqual(await self.how_is_it_sent(item), "press")

    async def test_prose_code_and_non_chords_are_typed(self) -> None:
        for item in TYPED:
            with self.subTest(item=item):
                self.assertEqual(await self.how_is_it_sent(item), "type")

    async def test_other_spellings_of_keys_and_chords_are_pressed(self) -> None:
        for item in ("esc", "Page_Down", "ctrl+alt+del", "super", "Ctrl+C", "ctrl+shift", "alt+tab", "ctrl+-", "shift+plus"):
            with self.subTest(item=item):
                self.assertEqual(await self.how_is_it_sent(item), "press")

    async def test_commands_and_file_names_are_typed(self) -> None:
        for item in ("notepad.exe", "echo Hello", "ls -la", "1-1"):
            with self.subTest(item=item):
                self.assertEqual(await self.how_is_it_sent(item), "type")

    async def test_a_plus_between_names_is_a_chord_only_when_every_leading_name_is_a_modifier(self) -> None:
        for item in ("ctrl+hello", "hello+ctrl", "enter+enter", "ctrl+x+y"):
            with self.subTest(item=item):
                self.assertEqual(await self.how_is_it_sent(item), "type")

    async def test_a_plus_sign_that_ends_a_name_is_text_not_a_chord(self) -> None:
        for item in ("i++", "C++", "a+", "x+", "+a", "+++"):
            with self.subTest(item=item):
                self.assertEqual(await self.how_is_it_sent(item), "type")

    async def test_a_single_character_is_always_typed_even_when_it_names_a_key(self) -> None:
        for item in ("a", "1", "+", "-", ".", "~", "?", " "):
            with self.subTest(item=item):
                self.assertEqual(await self.how_is_it_sent(item), "type")

    async def test_whitespace_only_items_are_typed_not_rejected(self) -> None:
        for item in ("  ", "\t\t", "   "):
            with self.subTest(item=item):
                self.assertEqual(await self.how_is_it_sent(item), "type")

    async def test_a_double_plus_is_typed_as_text(self) -> None:
        self.assertEqual(await self.how_is_it_sent("++"), "type")


# ================================================================================================
# What the tool does around the classification
# ================================================================================================


class SendKeysFlowTests(SendKeysTestCase):
    async def test_one_string_is_one_item(self) -> None:
        result = await self.send("enter")
        self.assertEqual(self.sent(), [("press", "enter")])
        self.assertEqual([c.text for c in result.content], ["Sent 1 key item(s) to Ubuntu Dev."])

    async def test_items_are_sent_in_order_one_at_a_time(self) -> None:
        result = await self.send(["win+r", "notepad.exe", "enter", "hello world", "Tab"])
        self.assertEqual(
            self.sent(),
            [("press", "win+r"), ("type", "notepad.exe"), ("press", "enter"), ("type", "hello world"), ("press", "Tab")],
        )
        self.assertEqual(result.content[0].text, "Sent 5 key item(s) to Ubuntu Dev.")

    async def test_every_keystroke_goes_to_the_vm_the_gate_resolved(self) -> None:
        self.target = Target(uuid="22222222-2222-2222-2222-222222222222", name="Windows 11", scope=MAC, client=None)
        result = await self.send(["win+r", "cmd"])
        self.assertEqual({event[1] for event in self.events if event[0] in {"press", "type"}}, {"22222222-2222-2222-2222-222222222222"})
        self.assertEqual(result.content[0].text, "Sent 2 key item(s) to Windows 11.")

    async def test_a_key_is_pressed_as_written_with_the_requested_delay(self) -> None:
        await self.send(["Ctrl+Shift+T"], delay_ms=120)
        press = next(event for event in self.events if event[0] == "press")
        self.assertEqual(press, ("press", UUID, ["Ctrl+Shift+T"], {"delay_ms": 120}))

    async def test_the_default_delay_is_50_ms(self) -> None:
        await self.send("F5")
        press = next(event for event in self.events if event[0] == "press")
        self.assertEqual(press[3], {"delay_ms": 50})

    async def test_text_is_typed_for_the_resolved_vm(self) -> None:
        await self.send("hello world")
        typed = next(event for event in self.events if event[0] == "type")
        self.assertEqual(typed[1:3], (UUID, "hello world"))

    async def test_the_gate_is_asked_for_input_on_the_requested_vm(self) -> None:
        await self.send("enter", vm="Ubuntu Dev")
        await self.send("enter")
        self.assertEqual(
            [event for event in self.events if event[0] == "target"],
            [("target", self.ctx, "Ubuntu Dev", "input"), ("target", self.ctx, None, "input")],
        )

    async def test_all_the_keys_are_one_audit_entry_around_the_work(self) -> None:
        await self.send(["win+r", "notepad.exe", "enter"])
        kinds = [event[0] for event in self.events]
        self.assertEqual(kinds, ["target", "audit", "press", "type", "press", "audit done"])
        audit = self.events[1]
        self.assertIs(audit[1], self.target)
        self.assertEqual(audit[2:], ("vm_send_keys", "3 key items"))

    async def test_a_refusal_from_the_gate_sends_and_audits_nothing(self) -> None:
        self.target_error = AgentControlError("Agent control is turned off for 'Ubuntu Dev'.")
        with self.assertRaises(AgentControlError):
            await self.send(["win+r", "notepad.exe"])
        self.assertEqual([event[0] for event in self.events], ["target"])

    async def test_a_failure_stops_the_sequence_and_is_audited_and_raised(self) -> None:
        self.press_errors["enter"] = ComputerError("the display is gone")
        with self.assertRaises(ComputerError):
            await self.send(["win+r", "enter", "notepad.exe"])
        self.assertEqual(self.sent(), [("press", "win+r"), ("press", "enter")], "nothing is sent after the failure")
        self.assertEqual([event[0] for event in self.events if event[0].startswith("audit")], ["audit", "audit failed"])
        self.assertEqual(self.events[-1], ("audit failed", "ComputerError"))

    async def test_the_requested_delay_applies_to_typed_text_too(self) -> None:
        await self.send(["hello"], delay_ms=120)
        typed = next(event for event in self.events if event[0] == "type")
        self.assertEqual(typed[3].get("delay_ms"), 120)


if __name__ == "__main__":
    unittest.main()
