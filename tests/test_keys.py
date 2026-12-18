"""Key names, chords and text-to-keystroke translation for a US-layout guest keyboard."""

import atexit
import dataclasses
import os
import random
import shutil
import string
import tempfile
import unittest

_HOME = tempfile.mkdtemp(prefix="pmcp-test-keys-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp.keys import (  # noqa: E402
    ALIASES,
    KEY_CODES,
    MODIFIERS,
    KeyEvent,
    char_events,
    chord_events,
    key_code,
    normalize_key,
    split_chord,
    text_events,
    typeable,
    untypeable_chars,
)

# --- an independent description of a US ANSI keyboard (not derived from the module under test) -------------

US_ROWS = [  # (unshifted legends, shifted legends) of each row, left to right
    ("`1234567890-=", "~!@#$%^&*()_+"),
    ("qwertyuiop[]\\", "QWERTYUIOP{}|"),
    ("asdfghjkl;'", 'ASDFGHJKL:"'),
    ("zxcvbnm,./", "ZXCVBNM<>?"),
]
PUNCTUATION_NAMES = {
    "`": "grave", "-": "minus", "=": "equal", "[": "bracketleft", "]": "bracketright", "\\": "backslash",
    ";": "semicolon", "'": "apostrophe", ",": "comma", ".": "period", "/": "slash",
}


def us_layout() -> dict[str, tuple[str, bool]]:
    """character -> (physical key name, needs shift) on a US keyboard."""

    layout: dict[str, tuple[str, bool]] = {" ": ("space", False), "\t": ("tab", False), "\n": ("return", False)}
    for plain, shifted in US_ROWS:
        for unshifted_char, shifted_char in zip(plain, shifted):
            name = PUNCTUATION_NAMES.get(unshifted_char, unshifted_char)
            layout[unshifted_char] = (name, False)
            layout[shifted_char] = (name, True)
    return layout


US = us_layout()
SHIFT = 50

# Well-known XFree86/evdev key numbers, written out from the keyboard's physical layout.
ANCHORS = {
    "escape": 9, "minus": 20, "equal": 21, "backspace": 22, "tab": 23, "bracketleft": 34, "bracketright": 35,
    "return": 36, "ctrl": 37, "semicolon": 47, "apostrophe": 48, "grave": 49, "shift": 50, "backslash": 51,
    "comma": 59, "period": 60, "slash": 61, "right_shift": 62, "alt": 64, "space": 65, "caps_lock": 66,
    "f11": 95, "f12": 96, "home": 97, "up": 98, "page_up": 99, "left": 100, "right": 102, "end": 103, "down": 104,
    "page_down": 105, "insert": 106, "delete": 107, "kp_enter": 108, "right_ctrl": 109, "right_alt": 113,
    "super": 115, "right_super": 116, "menu": 117,
}
ANCHORS.update({digit: 10 + i for i, digit in enumerate("1234567890")})
ANCHORS.update({letter: 24 + i for i, letter in enumerate("qwertyuiop")})
ANCHORS.update({letter: 38 + i for i, letter in enumerate("asdfghjkl")})
ANCHORS.update({letter: 52 + i for i, letter in enumerate("zxcvbnm")})
ANCHORS.update({f"f{n}": 66 + n for n in range(1, 11)})


def press_release(code: int) -> list[KeyEvent]:
    return [KeyEvent(code, True), KeyEvent(code, False)]


class KeyCodeTableTests(unittest.TestCase):
    def test_every_key_has_its_own_code(self) -> None:
        by_code: dict[int, list[str]] = {}
        for name, code in KEY_CODES.items():
            by_code.setdefault(code, []).append(name)
        self.assertEqual({c: n for c, n in by_code.items() if len(n) > 1}, {})

    def test_codes_match_the_physical_us_keyboard(self) -> None:
        for name, code in ANCHORS.items():
            with self.subTest(key=name):
                self.assertEqual(KEY_CODES[name], code)

    def test_letters_and_digits_are_all_present(self) -> None:
        for char in string.ascii_lowercase + string.digits:
            self.assertIn(char, KEY_CODES)

    def test_every_canonical_name_normalises_to_itself(self) -> None:
        for name in KEY_CODES:
            with self.subTest(key=name):
                self.assertEqual(normalize_key(name), name)
                self.assertEqual(key_code(name), KEY_CODES[name])

    def test_function_keys_run_f1_to_f20(self) -> None:
        for n in range(1, 21):
            self.assertIn(f"f{n}", KEY_CODES)

    def test_modifiers_are_real_keys(self) -> None:
        self.assertEqual(MODIFIERS, {"ctrl", "right_ctrl", "shift", "right_shift", "alt", "right_alt", "super", "right_super"})
        self.assertLessEqual(MODIFIERS, set(KEY_CODES))


class AliasTests(unittest.TestCase):
    def test_every_alias_points_at_a_real_key(self) -> None:
        missing = {alias: target for alias, target in ALIASES.items() if target not in KEY_CODES}
        self.assertEqual(missing, {})

    def test_no_alias_hides_a_canonical_key_name(self) -> None:
        self.assertEqual([alias for alias in ALIASES if alias in KEY_CODES], [])

    def test_every_alias_resolves_to_its_target(self) -> None:
        for alias, target in ALIASES.items():
            with self.subTest(alias=alias):
                self.assertEqual(normalize_key(alias), target)
                self.assertEqual(key_code(alias), KEY_CODES[target])

    def test_aliases_are_case_insensitive(self) -> None:
        for alias, target in ALIASES.items():
            if alias.strip():
                for variant in (alias.upper(), alias.title(), alias.swapcase()):
                    with self.subTest(alias=variant):
                        self.assertEqual(normalize_key(variant), target)

    def test_common_agent_spellings(self) -> None:
        expected = {
            "Enter": "return", "RETURN": "return", "Esc": "escape", "Escape": "escape", "Del": "delete",
            "Control": "ctrl", "Ctrl": "ctrl", "Control_L": "ctrl", "Option": "alt", "Alt_L": "alt", "AltGr": "right_alt",
            "Win": "super", "Windows": "super", "Cmd": "super", "Command": "super", "Meta": "super", "Super_L": "super",
            "ArrowUp": "up", "arrow_down": "down", "Prior": "page_up", "Next": "page_down", "PgDn": "page_down",
            "Spacebar": "space", "Backspace": "backspace", "BackSpace": "backspace", "Tab": "tab",
            "CapsLock": "caps_lock", "NumLock": "num_lock", "PrintScreen": "print_screen", "F5": "f5", "f12": "f12",
            "plus": "equal", "dash": "minus", "tilde": "grave", "dot": "period",
        }
        for spelling, name in expected.items():
            with self.subTest(spelling=spelling):
                self.assertEqual(normalize_key(spelling), name)

    def test_separators_may_be_dashes_spaces_underscores_or_absent(self) -> None:
        for spelling, name in {
            "Page-Down": "page_down", "page down": "page_down", "PageDown": "page_down", "Page_Down": "page_down",
            "Caps Lock": "caps_lock", "caps-lock": "caps_lock", "Right-Ctrl": "right_ctrl", "right ctrl": "right_ctrl",
            "RightCtrl": "right_ctrl", "kp-enter": "kp_enter", "KP Enter": "kp_enter", "Volume-Up": "volume_up",
        }.items():
            with self.subTest(spelling=spelling):
                self.assertEqual(normalize_key(spelling), name)

    def test_surrounding_whitespace_is_ignored(self) -> None:
        self.assertEqual(normalize_key("  Return \n"), "return")

    def test_single_characters(self) -> None:
        for char in string.ascii_letters:
            with self.subTest(char=char):
                self.assertEqual(normalize_key(char), char.lower())
        for char in string.digits:
            self.assertEqual(normalize_key(char), char)
        for char, name in PUNCTUATION_NAMES.items():
            with self.subTest(char=char):
                self.assertEqual(normalize_key(char), name)
        self.assertEqual(normalize_key(" "), "space")
        self.assertEqual(normalize_key("+"), "equal")

    def test_a_lone_space_is_the_space_bar_but_blank_text_is_an_error(self) -> None:
        self.assertEqual(normalize_key(" "), "space")
        for blank in ("", "  ", "\t", "\n"):
            with self.subTest(blank=blank):
                with self.assertRaisesRegex(ValueError, "empty key name"):
                    normalize_key(blank)

    def test_unknown_key_error_names_the_key_and_lists_what_works(self) -> None:
        with self.assertRaises(ValueError) as caught:
            normalize_key("Hyper_L")
        message = str(caught.exception)
        self.assertIn("Unknown key 'Hyper_L'", message)
        for hint in ("'Return'", "'Escape'", "'Tab'", "'ctrl'", "'shift'", "'alt'", "'super'", "'F5'", "'Page_Down'", "single character"):
            self.assertIn(hint, message)

    def test_unknown_keys_of_every_shape_are_rejected(self) -> None:
        for bad in ("f99", "ctrl_alt", "enterr", "ñ", "日", "😀", "ctrl+c", "ab"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    normalize_key(bad)


class ChordTests(unittest.TestCase):
    def test_split_chord_basics(self) -> None:
        self.assertEqual(split_chord("ctrl+shift+t"), ["ctrl", "shift", "t"])
        self.assertEqual(split_chord("Return"), ["Return"])
        self.assertEqual(split_chord("alt+F4"), ["alt", "F4"])
        self.assertEqual(split_chord(" ctrl + c "), ["ctrl", "c"])

    def test_a_literal_plus_at_the_end_means_shift_equal(self) -> None:
        self.assertEqual(split_chord("ctrl++"), ["ctrl", "shift", "equal"])
        self.assertEqual(split_chord("ctrl+shift++"), ["ctrl", "shift", "shift", "equal"])
        self.assertEqual(split_chord("alt+++"), ["alt", "shift", "equal"])

    def test_a_lone_plus_is_shift_equal(self) -> None:
        self.assertEqual(split_chord("+"), ["shift", "equal"])
        self.assertEqual(split_chord(" + "), ["shift", "equal"])

    def test_the_word_plus_is_the_equal_key_without_shift(self) -> None:
        events = chord_events("ctrl+plus")
        self.assertEqual([e.code for e in events if e.pressed], [KEY_CODES["ctrl"], KEY_CODES["equal"]])

    def test_a_trailing_separator_is_dropped(self) -> None:
        self.assertEqual(split_chord("ctrl+"), ["ctrl"])

    def test_empty_chords_are_rejected(self) -> None:
        for empty in ("", "   ", "\n"):
            with self.subTest(empty=empty):
                with self.assertRaisesRegex(ValueError, "empty key chord"):
                    split_chord(empty)
                with self.assertRaises(ValueError):
                    chord_events(empty)

    def test_chord_presses_in_order_and_releases_in_reverse(self) -> None:
        ctrl, shift, t = KEY_CODES["ctrl"], KEY_CODES["shift"], KEY_CODES["t"]
        self.assertEqual(
            chord_events("ctrl+shift+t"),
            [KeyEvent(ctrl, True), KeyEvent(shift, True), KeyEvent(t, True), KeyEvent(t, False), KeyEvent(shift, False), KeyEvent(ctrl, False)],
        )

    def test_single_key_chord(self) -> None:
        self.assertEqual(chord_events("Return"), press_release(36))
        self.assertEqual(chord_events("F5"), press_release(KEY_CODES["f5"]))

    def test_literal_plus_chord_events(self) -> None:
        ctrl, shift, equal = KEY_CODES["ctrl"], KEY_CODES["shift"], KEY_CODES["equal"]
        self.assertEqual(
            chord_events("ctrl++"),
            [KeyEvent(ctrl, True), KeyEvent(shift, True), KeyEvent(equal, True),
             KeyEvent(equal, False), KeyEvent(shift, False), KeyEvent(ctrl, False)],
        )
        self.assertEqual(
            chord_events("+"),
            [KeyEvent(shift, True), KeyEvent(equal, True), KeyEvent(equal, False), KeyEvent(shift, False)],
        )

    def test_aliases_work_inside_chords(self) -> None:
        self.assertEqual(chord_events("Cmd+Space"), chord_events("super+space"))
        self.assertEqual(chord_events("Control+Alt+Delete"), chord_events("ctrl+alt+del"))

    def test_an_unknown_key_in_a_chord_names_the_culprit(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unknown key 'bogus'"):
            chord_events("ctrl+bogus")

    def test_every_chord_leaves_nothing_held(self) -> None:
        for chord in ("ctrl+shift+t", "alt+F4", "super+space", "ctrl++", "+", "Return", "ctrl+alt+Delete"):
            with self.subTest(chord=chord):
                self.assertBalanced(chord_events(chord))

    def assertBalanced(self, events: list[KeyEvent]) -> None:
        held: set[int] = set()
        for event in events:
            if event.pressed:
                held.add(event.code)
            else:
                self.assertIn(event.code, held, "released a key that was not held")
                held.discard(event.code)
        self.assertEqual(held, set(), "keys left held down")


class TextEventTests(unittest.TestCase):
    def expected(self, char: str) -> list[KeyEvent]:
        name, shifted = US[char]
        code = KEY_CODES[name]
        if shifted:
            return [KeyEvent(SHIFT, True), *press_release(code), KeyEvent(SHIFT, False)]
        return press_release(code)

    def test_the_oracle_covers_all_of_printable_ascii(self) -> None:
        printable = {chr(c) for c in range(0x20, 0x7F)} | {"\t", "\n"}
        self.assertEqual(set(US), printable)

    def test_every_printable_ascii_character_types_with_the_right_key_and_shift(self) -> None:
        for char in sorted(US):
            with self.subTest(char=char):
                self.assertEqual(text_events(char), self.expected(char))
                self.assertEqual(char_events(char), self.expected(char))

    def test_uppercase_letters_and_shifted_symbols_use_shift_but_others_do_not(self) -> None:
        for char in string.ascii_uppercase + '~!@#$%^&*()_+{}|:"<>?':
            with self.subTest(char=char):
                self.assertEqual(text_events(char)[0], KeyEvent(SHIFT, True))
                self.assertEqual(text_events(char)[-1], KeyEvent(SHIFT, False))
        for char in string.ascii_lowercase + string.digits + "`-=[]\\;',./ \t\n":
            with self.subTest(char=char):
                self.assertNotIn(SHIFT, [e.code for e in text_events(char)])

    def test_hello_world(self) -> None:
        keys = lambda name: KEY_CODES[name]  # noqa: E731
        expected = [
            KeyEvent(SHIFT, True), *press_release(keys("h")), KeyEvent(SHIFT, False),
            *press_release(keys("e")), *press_release(keys("l")), *press_release(keys("l")), *press_release(keys("o")),
            *press_release(keys("comma")), *press_release(keys("space")),
            KeyEvent(SHIFT, True), *press_release(keys("w")), KeyEvent(SHIFT, False),
            *press_release(keys("o")), *press_release(keys("r")), *press_release(keys("l")), *press_release(keys("d")),
            KeyEvent(SHIFT, True), *press_release(keys("1")), KeyEvent(SHIFT, False),
        ]
        self.assertEqual(text_events("Hello, World!"), expected)

    def test_newline_and_tab_are_keys_and_carriage_return_is_dropped(self) -> None:
        self.assertEqual(text_events("a\nb"), [*press_release(KEY_CODES["a"]), *press_release(36), *press_release(KEY_CODES["b"])])
        self.assertEqual(text_events("\t"), press_release(KEY_CODES["tab"]))
        self.assertEqual(text_events("a\r\nb"), text_events("a\nb"), "CRLF must press Return once")
        self.assertEqual(text_events("\r"), [])
        self.assertEqual(char_events("\r"), [])

    def test_empty_text_has_no_events(self) -> None:
        self.assertEqual(text_events(""), [])

    def test_text_is_the_concatenation_of_its_characters(self) -> None:
        rng = random.Random(1234)
        alphabet = [chr(c) for c in range(0x20, 0x7F)] + ["\t", "\n"]
        for _ in range(20):
            text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
            with self.subTest(text=text):
                self.assertEqual(text_events(text), [e for char in text for e in text_events(char)])

    def test_typing_never_leaves_a_key_or_shift_held_and_never_double_presses(self) -> None:
        rng = random.Random(99)
        alphabet = [chr(c) for c in range(0x20, 0x7F)] + ["\t", "\n"]
        text = "".join(rng.choice(alphabet) for _ in range(500))
        held: set[int] = set()
        for event in text_events(text):
            if event.pressed:
                self.assertNotIn(event.code, held, "pressed a key that was already down")
                held.add(event.code)
            else:
                self.assertIn(event.code, held)
                held.discard(event.code)
        self.assertEqual(held, set())

    def test_shift_is_never_held_while_an_unshifted_character_is_typed(self) -> None:
        events = text_events("aBc")
        shift_down = False
        for event in events:
            if event.code == SHIFT:
                shift_down = event.pressed
            elif event.pressed:
                letter = {v: k for k, v in KEY_CODES.items()}[event.code]
                self.assertEqual(shift_down, letter == "b", f"shift state wrong for {letter!r}")

    def test_characters_with_no_us_key_cannot_be_typed_and_say_how_to_paste_instead(self) -> None:
        for char in ("é", "ñ", "日", "€", "😀", "\x00", "\x1b", "\x7f", "\x0b", "\x0c", " ", "“"):
            with self.subTest(char=char):
                self.assertIsNone(char_events(char))
                self.assertFalse(typeable(char))
                with self.assertRaises(ValueError) as caught:
                    text_events("ok" + char)
                self.assertIn(repr(char), str(caught.exception))
                self.assertIn("method='paste'", str(caught.exception))

    def test_typeable_and_untypeable_chars(self) -> None:
        self.assertTrue(typeable("Hello, World! 123\n\t"))
        self.assertTrue(typeable(""))
        self.assertFalse(typeable("héllo"))
        self.assertEqual(untypeable_chars("hello"), [])
        self.assertEqual(untypeable_chars("aé日éa😀"), sorted({"é", "日", "😀"}))

    def test_nothing_is_emitted_for_text_that_fails_halfway(self) -> None:
        with self.assertRaises(ValueError):
            text_events("fine until é")


class KeyEventTests(unittest.TestCase):
    def test_key_events_are_immutable_values(self) -> None:
        event = KeyEvent(36, True)
        self.assertEqual(event, KeyEvent(36, True))
        self.assertNotEqual(event, KeyEvent(36, False))
        self.assertEqual(len({event, KeyEvent(36, True)}), 1)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            event.code = 1  # type: ignore[misc]

    def test_key_code_helper(self) -> None:
        self.assertEqual(key_code("Enter"), 36)
        self.assertEqual(key_code("ctrl"), 37)
        self.assertEqual(key_code("A"), KEY_CODES["a"])
        with self.assertRaises(ValueError):
            key_code("nonsense")


if __name__ == "__main__":
    unittest.main()
