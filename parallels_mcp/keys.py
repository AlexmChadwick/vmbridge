"""Key names, chords, and text-to-keystroke translation for Parallels guests.

Parallels identifies keys by *virtual key code* (``PRL_KEY`` in the Parallels C API
Reference), which are the legacy XFree86 key numbers: physical key positions on a
US ANSI keyboard. Typing text therefore means mapping each character to the key
and Shift state that produces it on a US layout. Characters with no such key
(emoji, accented letters, CJK) cannot be typed as keystrokes; callers paste those
through the guest clipboard instead.
"""

from __future__ import annotations

from dataclasses import dataclass

# Physical keys -> PRL_KEY codes.
KEY_CODES: dict[str, int] = {
    "escape": 9,
    "1": 10,
    "2": 11,
    "3": 12,
    "4": 13,
    "5": 14,
    "6": 15,
    "7": 16,
    "8": 17,
    "9": 18,
    "0": 19,
    "minus": 20,
    "equal": 21,
    "backspace": 22,
    "tab": 23,
    "q": 24,
    "w": 25,
    "e": 26,
    "r": 27,
    "t": 28,
    "y": 29,
    "u": 30,
    "i": 31,
    "o": 32,
    "p": 33,
    "bracketleft": 34,
    "bracketright": 35,
    "return": 36,
    "ctrl": 37,
    "a": 38,
    "s": 39,
    "d": 40,
    "f": 41,
    "g": 42,
    "h": 43,
    "j": 44,
    "k": 45,
    "l": 46,
    "semicolon": 47,
    "apostrophe": 48,
    "grave": 49,
    "shift": 50,
    "backslash": 51,
    "z": 52,
    "x": 53,
    "c": 54,
    "v": 55,
    "b": 56,
    "n": 57,
    "m": 58,
    "comma": 59,
    "period": 60,
    "slash": 61,
    "right_shift": 62,
    "kp_multiply": 63,
    "alt": 64,
    "space": 65,
    "caps_lock": 66,
    "f1": 67,
    "f2": 68,
    "f3": 69,
    "f4": 70,
    "f5": 71,
    "f6": 72,
    "f7": 73,
    "f8": 74,
    "f9": 75,
    "f10": 76,
    "num_lock": 77,
    "scroll_lock": 78,
    "kp_7": 79,
    "kp_8": 80,
    "kp_9": 81,
    "kp_subtract": 82,
    "kp_4": 83,
    "kp_5": 84,
    "kp_6": 85,
    "kp_add": 86,
    "kp_1": 87,
    "kp_2": 88,
    "kp_3": 89,
    "kp_0": 90,
    "kp_decimal": 91,
    "print_screen": 92,
    "f11": 95,
    "f12": 96,
    "home": 97,
    "up": 98,
    "page_up": 99,
    "left": 100,
    "right": 102,
    "end": 103,
    "down": 104,
    "page_down": 105,
    "insert": 106,
    "delete": 107,
    "kp_enter": 108,
    "right_ctrl": 109,
    "pause": 110,
    "kp_divide": 112,
    "right_alt": 113,
    "super": 115,
    "right_super": 116,
    "menu": 117,
    "media_next": 118,
    "media_previous": 119,
    "media_stop": 120,
    "media_play_pause": 121,
    "volume_mute": 122,
    "volume_up": 123,
    "volume_down": 124,
    "f13": 152,
    "f14": 153,
    "f15": 154,
    "f16": 155,
    "f17": 156,
    "f18": 157,
    "f19": 158,
    "f20": 159,
    "kp_equal": 164,
    "sysrq": 167,
}

# Every spelling agents commonly use (xdotool keysyms, Playwright, pyautogui,
# Windows/macOS names) -> canonical name above. Lookups are case-insensitive.
ALIASES: dict[str, str] = {
    "esc": "escape",
    "enter": "return",
    "ret": "return",
    "cr": "return",
    "lf": "return",
    "back_space": "backspace",
    "bksp": "backspace",
    "bs": "backspace",
    "del": "delete",
    "ins": "insert",
    "spacebar": "space",
    " ": "space",
    "control": "ctrl",
    "control_l": "ctrl",
    "ctrl_l": "ctrl",
    "lctrl": "ctrl",
    "left_ctrl": "ctrl",
    "leftctrl": "ctrl",
    "control_r": "right_ctrl",
    "ctrl_r": "right_ctrl",
    "rctrl": "right_ctrl",
    "rightctrl": "right_ctrl",
    "shift_l": "shift",
    "lshift": "shift",
    "left_shift": "shift",
    "leftshift": "shift",
    "shift_r": "right_shift",
    "rshift": "right_shift",
    "rightshift": "right_shift",
    "alt_l": "alt",
    "lalt": "alt",
    "left_alt": "alt",
    "leftalt": "alt",
    "option": "alt",
    "opt": "alt",
    "meta_l": "alt",
    "alt_r": "right_alt",
    "ralt": "right_alt",
    "right_option": "right_alt",
    "altgr": "right_alt",
    "iso_level3_shift": "right_alt",
    "win": "super",
    "windows": "super",
    "lwin": "super",
    "left_win": "super",
    "super_l": "super",
    "cmd": "super",
    "command": "super",
    "meta": "super",
    "os": "super",
    "rwin": "right_super",
    "right_win": "right_super",
    "super_r": "right_super",
    "right_cmd": "right_super",
    "apps": "menu",
    "context_menu": "menu",
    "contextmenu": "menu",
    "arrowup": "up",
    "arrow_up": "up",
    "arrowdown": "down",
    "arrow_down": "down",
    "arrowleft": "left",
    "arrow_left": "left",
    "arrowright": "right",
    "arrow_right": "right",
    "prior": "page_up",
    "pageup": "page_up",
    "pgup": "page_up",
    "next": "page_down",
    "pagedown": "page_down",
    "pgdn": "page_down",
    "capslock": "caps_lock",
    "numlock": "num_lock",
    "scrolllock": "scroll_lock",
    "print": "print_screen",
    "printscreen": "print_screen",
    "prtsc": "print_screen",
    "prtscr": "print_screen",
    "break": "pause",
    "-": "minus",
    "_": "minus",
    "dash": "minus",
    "hyphen": "minus",
    "=": "equal",
    "equals": "equal",
    "plus": "equal",
    "[": "bracketleft",
    "]": "bracketright",
    "leftbracket": "bracketleft",
    "rightbracket": "bracketright",
    ";": "semicolon",
    "'": "apostrophe",
    "quote": "apostrophe",
    "`": "grave",
    "backtick": "grave",
    "backquote": "grave",
    "tilde": "grave",
    "\\": "backslash",
    ",": "comma",
    ".": "period",
    "dot": "period",
    "/": "slash",
    "kp_star": "kp_multiply",
    "kp_minus": "kp_subtract",
    "kp_plus": "kp_add",
    "kp_slash": "kp_divide",
    "kp_period": "kp_decimal",
    "kp_return": "kp_enter",
    "audiomute": "volume_mute",
    "audiolowervolume": "volume_down",
    "audioraisevolume": "volume_up",
    "audioplay": "media_play_pause",
    "audionext": "media_next",
    "audioprev": "media_previous",
    "xf86audiomute": "volume_mute",
    "xf86audiolowervolume": "volume_down",
    "xf86audioraisevolume": "volume_up",
}

MODIFIERS = {"ctrl", "right_ctrl", "shift", "right_shift", "alt", "right_alt", "super", "right_super"}

# US-layout characters -> (key, needs shift)
_UNSHIFTED = {
    "`": "grave",
    "-": "minus",
    "=": "equal",
    "[": "bracketleft",
    "]": "bracketright",
    "\\": "backslash",
    ";": "semicolon",
    "'": "apostrophe",
    ",": "comma",
    ".": "period",
    "/": "slash",
    " ": "space",
    "\t": "tab",
    "\n": "return",
}
_SHIFTED = {
    "~": "grave",
    "!": "1",
    "@": "2",
    "#": "3",
    "$": "4",
    "%": "5",
    "^": "6",
    "&": "7",
    "*": "8",
    "(": "9",
    ")": "0",
    "_": "minus",
    "+": "equal",
    "{": "bracketleft",
    "}": "bracketright",
    "|": "backslash",
    ":": "semicolon",
    '"': "apostrophe",
    "<": "comma",
    ">": "period",
    "?": "slash",
}


@dataclass(frozen=True, slots=True)
class KeyEvent:
    """One press or release of a PRL_KEY code."""

    code: int
    pressed: bool


def normalize_key(name: str) -> str:
    """Return the canonical key name for any accepted spelling, or raise ValueError."""

    raw = name.strip()
    if raw == "":
        if name == " ":
            return "space"
        raise ValueError("empty key name")
    if raw == "+":
        return "equal"
    lowered = raw.lower().replace("-", "_") if len(raw) > 1 else raw.lower()
    lowered = lowered.replace(" ", "_")
    if lowered in KEY_CODES:
        return lowered
    if lowered in ALIASES:
        return ALIASES[lowered]
    compact = lowered.replace("_", "")
    if compact in ALIASES:
        return ALIASES[compact]
    if compact in KEY_CODES:
        return compact
    raise ValueError(
        f"Unknown key {name!r}. Use names like 'Return', 'Escape', 'Tab', 'ctrl', 'shift', "
        "'alt', 'super' (Windows key / macOS Command), 'F5', 'Page_Down', or a single character."
    )


def key_code(name: str) -> int:
    return KEY_CODES[normalize_key(name)]


def split_chord(chord: str) -> list[str]:
    """Split ``"ctrl+shift+t"`` into key names, keeping a literal ``+`` usable."""

    text = chord.strip()
    if not text:
        raise ValueError("empty key chord")
    if text == "+":
        return ["shift", "equal"]
    parts: list[str] = []
    token = ""
    for index, char in enumerate(text):
        if char == "+" and token:
            parts.append(token)
            token = ""
        elif char == "+" and not token and (index == len(text) - 1 or text[index + 1] == "+"):
            token = "+"
        else:
            token += char
    if token:
        parts.append(token)
    names: list[str] = []
    for part in parts:
        if part == "+":
            names.extend(["shift", "equal"])
        else:
            names.append(part.strip() or part)
    return names


def chord_events(chord: str) -> list[KeyEvent]:
    """Press every key of a chord in order, then release them in reverse."""

    codes = [key_code(name) for name in split_chord(chord)]
    return [KeyEvent(code, True) for code in codes] + [KeyEvent(code, False) for code in reversed(codes)]


def char_events(char: str) -> list[KeyEvent] | None:
    """Keystrokes for one character on a US layout, or None if it has no key."""

    if char == "\r":
        return []
    if "a" <= char <= "z" or "0" <= char <= "9":
        code = KEY_CODES[char]
        return [KeyEvent(code, True), KeyEvent(code, False)]
    if "A" <= char <= "Z":
        code = KEY_CODES[char.lower()]
        shift = KEY_CODES["shift"]
        return [KeyEvent(shift, True), KeyEvent(code, True), KeyEvent(code, False), KeyEvent(shift, False)]
    if char in _UNSHIFTED:
        code = KEY_CODES[_UNSHIFTED[char]]
        return [KeyEvent(code, True), KeyEvent(code, False)]
    if char in _SHIFTED:
        code = KEY_CODES[_SHIFTED[char]]
        shift = KEY_CODES["shift"]
        return [KeyEvent(shift, True), KeyEvent(code, True), KeyEvent(code, False), KeyEvent(shift, False)]
    return None


def typeable(text: str) -> bool:
    return all(char_events(char) is not None for char in text)


def untypeable_chars(text: str) -> list[str]:
    return sorted({char for char in text if char_events(char) is None})


def text_events(text: str) -> list[KeyEvent]:
    events: list[KeyEvent] = []
    for char in text:
        produced = char_events(char)
        if produced is None:
            raise ValueError(
                f"Character {char!r} cannot be typed as US-layout keystrokes; "
                "use method='paste' to send it through the guest clipboard."
            )
        events.extend(produced)
    return events
