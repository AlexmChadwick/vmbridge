import asyncio
from dataclasses import FrozenInstanceError
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest.mock import AsyncMock, patch
import zlib

from parallels_mcp import ocr
from parallels_mcp.ocr import (
    OcrTimeoutError,
    OcrUnavailableError,
    TextBox,
    find_in_boxes,
    locate_text,
    normalize_text,
    normalized_rect_to_pixels,
    recognize_text,
)

# Non-ASCII text is built from names and code points on purpose: the look-alike letters this module folds
# must never appear literally in source files, where they cannot be told apart from Latin ones.
ELLIPSIS = "\N{HORIZONTAL ELLIPSIS}"
CYRILLIC_TYPE = "".join(chr(code_point) for code_point in (0x0422, 0x0443, 0x0440, 0x0435))  # looks like "Type"
SAVE_JA = "\N{CJK UNIFIED IDEOGRAPH-4FDD}\N{CJK UNIFIED IDEOGRAPH-5B58}"  # "save" in Japanese and Chinese
CANCEL_JA = (  # "cancel" in Japanese
    "\N{KATAKANA LETTER KI}\N{KATAKANA LETTER SMALL YA}\N{KATAKANA LETTER N}\N{KATAKANA LETTER SE}\N{KATAKANA LETTER RU}"
)
HAS_VISION_HOST = sys.platform == "darwin" and shutil.which("osascript")
VISION_TIMEOUT = 120.0  # the first recognition after an OS update can take most of a minute


def box(text: str, x: int = 0, y: int = 0, width: int = 40, height: int = 12, confidence: float = 1.0) -> TextBox:
    return TextBox(text, confidence, x, y, width, height)


def vision_rect(x: float, y: float, w: float, h: float, width: int, height: int) -> list[float]:
    """The rectangle Vision reports for a top-left pixel box: normalised, origin at the bottom-left."""

    return [x / width, 1.0 - (y + h) / height, w / width, h / height]


def line(text: str, x: float, y: float, w: float, h: float, width: int = 1024, height: int = 768, conf: float = 1.0) -> dict:
    return {"t": text, "c": conf, "r": vision_rect(x, y, w, h, width, height)}


def match(index: int, text: str, x: float, y: float, w: float, h: float, before: str = "", after: str = "",
          candidate: int = 0, width: int = 1024, height: int = 768) -> dict:
    return {"i": index, "k": candidate, "t": text, "c": 1.0, "r": vision_rect(x, y, w, h, width, height),
            "b": before, "a": after}


def texts(boxes: list[TextBox]) -> list[str]:
    return [b.text for b in boxes]


class SourceHygieneTests(unittest.TestCase):
    def test_module_and_script_are_plain_ascii(self) -> None:
        # Folding tables full of look-alike characters are unreviewable if they are written literally.
        self.assertTrue(Path(ocr.__file__).read_text(encoding="utf-8").isascii())
        self.assertTrue(ocr._JXA_SCRIPT.isascii())

    def test_script_is_a_constant_with_no_template_slots(self) -> None:
        for marker in ("{query}", "%s", "{0}", "{image}"):
            self.assertNotIn(marker, ocr._JXA_SCRIPT)

    def test_fold_tables_are_sound(self) -> None:
        for source, target in ocr._FOLD.items():
            self.assertEqual(len(source), 1)
            self.assertNotEqual(source, target)
            self.assertTrue(target.isascii(), f"{source!r} folds to a non-ASCII {target!r}")
        for source in ocr._CYRILLIC_LOOKALIKES:
            self.assertTrue(unicodedata.name(source).startswith("CYRILLIC"), unicodedata.name(source))
        self.assertEqual(ocr._FOLD, {**ocr._PUNCTUATION, **ocr._CYRILLIC_LOOKALIKES})


class NormalizeTextTests(unittest.TestCase):
    def test_typography_becomes_ascii(self) -> None:
        self.assertEqual(normalize_text(f"Save As{ELLIPSIS}"), "save as...")
        curly = "\N{LEFT DOUBLE QUOTATION MARK}Don\N{RIGHT SINGLE QUOTATION MARK}t\N{RIGHT DOUBLE QUOTATION MARK}"
        self.assertEqual(normalize_text(curly), "\"don't\"")
        dashes = "a \N{EN DASH} b \N{EM DASH} c \N{MINUS SIGN} d \N{NON-BREAKING HYPHEN} e"
        self.assertEqual(normalize_text(dashes), "a - b - c - d - e")

    def test_whitespace_is_collapsed_and_stripped(self) -> None:
        messy = "  Save\t\n  As\N{NO-BREAK SPACE}\N{EM SPACE}now \r\n"
        self.assertEqual(normalize_text(messy), "save as now")
        self.assertEqual(normalize_text(" \t\n "), "")

    def test_compatibility_forms_are_folded_by_nfkc(self) -> None:
        self.assertEqual(normalize_text("\N{FULLWIDTH LATIN CAPITAL LETTER S}ave"), "save")
        self.assertEqual(normalize_text("\N{LATIN SMALL LIGATURE FI}le"), "file")
        self.assertEqual(normalize_text("x\N{SUPERSCRIPT TWO}"), "x2")
        self.assertEqual(normalize_text("(\N{FULLWIDTH LEFT PARENTHESIS}foo\N{FULLWIDTH RIGHT PARENTHESIS})"), "((foo))")

    def test_case_is_folded_unless_asked_not_to(self) -> None:
        self.assertEqual(normalize_text("Save As"), "save as")
        self.assertEqual(normalize_text("Save As", case_sensitive=True), "Save As")
        sharp_s = "Stra\N{LATIN SMALL LETTER SHARP S}e"
        self.assertEqual(normalize_text(sharp_s), normalize_text("STRASSE"))
        self.assertEqual(normalize_text(sharp_s, case_sensitive=True), sharp_s)

    def test_invisible_format_characters_are_dropped(self) -> None:
        self.assertEqual(normalize_text("Sa\N{ZERO WIDTH SPACE}ve\N{SOFT HYPHEN}"), "save")
        self.assertEqual(normalize_text("Save \N{ZERO WIDTH SPACE} As"), "save as")
        self.assertEqual(normalize_text("\N{ZERO WIDTH SPACE}\N{WORD JOINER}"), "")

    def test_cyrillic_lookalikes_match_the_latin_word(self) -> None:
        self.assertEqual(normalize_text(CYRILLIC_TYPE + " of  installation"), normalize_text("Type of installation"))
        self.assertEqual(normalize_text(CYRILLIC_TYPE, case_sensitive=True), "Type")

    def test_genuine_cyrillic_words_stay_distinct(self) -> None:
        self.assertNotEqual(normalize_text("\N{CYRILLIC CAPITAL LETTER BE}ye"), normalize_text("bye"))
        self.assertNotEqual(normalize_text("Hello"), normalize_text("Hell"))

    def test_is_idempotent(self) -> None:
        for sample in (f"Save As{ELLIPSIS}", CYRILLIC_TYPE, "  a\tb  ", "Stra\N{LATIN SMALL LETTER SHARP S}e"):
            once = normalize_text(sample)
            self.assertEqual(normalize_text(once), once)


class TextBoxTests(unittest.TestCase):
    def test_center_is_the_middle_of_the_box(self) -> None:
        self.assertEqual(TextBox("Next", 1.0, 892, 694, 38, 12).center, (911, 700))
        self.assertEqual(TextBox("x", 1.0, 10, 20, 5, 7).center, (12, 23))
        self.assertEqual(TextBox("x", 1.0, 0, 0, 1, 1).center, (0, 0))

    def test_to_dict_has_the_documented_shape(self) -> None:
        as_dict = TextBox("Next", 0.5, 892, 694, 38, 12).to_dict()
        self.assertEqual(
            as_dict,
            {"text": "Next", "confidence": 0.5, "box": [892, 694, 38, 12], "center": [911, 700]},
        )
        self.assertIsInstance(as_dict["box"], list)
        self.assertIsInstance(as_dict["center"], list)
        self.assertEqual(json.loads(json.dumps(as_dict)), as_dict)

    def test_is_immutable_hashable_and_slotted(self) -> None:
        original = TextBox("a", 1.0, 0, 0, 1, 1)
        with self.assertRaises(FrozenInstanceError):
            original.x = 3  # type: ignore[misc]
        self.assertFalse(hasattr(original, "__dict__"))
        self.assertEqual(original, TextBox("a", 1.0, 0, 0, 1, 1))
        self.assertEqual(len({original, TextBox("a", 1.0, 0, 0, 1, 1)}), 1)


class PixelBoxTests(unittest.TestCase):
    def test_origin_flips_from_bottom_left_to_top_left(self) -> None:
        # Vision's bottom-left quadrant is the lower-left quadrant of the picture: y starts halfway down.
        self.assertEqual(normalized_rect_to_pixels((0, 0, 0.5, 0.5), 200, 100), (0, 50, 100, 50))
        self.assertEqual(normalized_rect_to_pixels((0.5, 0.5, 0.5, 0.5), 200, 100), (100, 0, 100, 50))
        self.assertEqual(normalized_rect_to_pixels((0, 0, 1, 1), 200, 100), (0, 0, 200, 100))

    def test_scales_with_the_image_size_it_is_given(self) -> None:
        self.assertEqual(normalized_rect_to_pixels((0.25, 0.5, 0.25, 0.25), 400, 400), (100, 100, 100, 100))
        self.assertEqual(normalized_rect_to_pixels((0.25, 0.5, 0.25, 0.25), 640, 480), (160, 120, 160, 120))

    def test_reproduces_a_real_vision_box(self) -> None:
        # The "Next" button of a 1024x768 installer screenshot, as the rectangle Vision reported for it.
        rect = vision_rect(892, 694, 38, 12, 1024, 768)
        self.assertEqual(normalized_rect_to_pixels(rect, 1024, 768), (892, 694, 38, 12))

    def test_edges_round_outwards_so_the_box_contains_its_text(self) -> None:
        # Edges at 10.6..20.4 and 20.6..30.4: rounding to nearest would shrink the box; outwards grows it.
        rect = [10.6 / 100, 1 - 30.4 / 50, (20.4 - 10.6) / 100, (30.4 - 20.6) / 50]
        self.assertEqual(normalized_rect_to_pixels(rect, 100, 50), (10, 20, 11, 11))
        rect = [10.4 / 100, 1 - 30.6 / 50, (20.6 - 10.4) / 100, (30.6 - 20.4) / 50]
        self.assertEqual(normalized_rect_to_pixels(rect, 100, 50), (10, 20, 11, 11))

    def test_float_noise_does_not_grow_the_box(self) -> None:
        for noise in (-1e-9, 0.0, 1e-9):
            rect = vision_rect(892 + noise, 694 + noise, 38, 12, 1024, 768)
            self.assertEqual(normalized_rect_to_pixels(rect, 1024, 768), (892, 694, 38, 12), noise)

    def test_clamped_to_the_image(self) -> None:
        self.assertEqual(normalized_rect_to_pixels((-0.1, -0.1, 1.5, 1.5), 100, 100), (0, 0, 100, 100))
        x, y, w, h = normalized_rect_to_pixels((0.9, 0.9, 0.5, 0.5), 100, 100)
        self.assertTrue(x + w <= 100 and y >= 0 and h >= 1)

    def test_degenerate_and_outside_boxes_are_one_pixel(self) -> None:
        self.assertEqual(normalized_rect_to_pixels((0.5, 0.5, 0, 0), 100, 100), (50, 50, 1, 1))
        self.assertEqual(normalized_rect_to_pixels((2.0, 0.5, 0.1, 0.1), 100, 100)[2:], (1, 10))
        x, y, w, h = normalized_rect_to_pixels((2.0, 2.0, 0.1, 0.1), 100, 80)
        self.assertEqual((x, w, h), (99, 1, 1))
        self.assertGreaterEqual(y, 0)

    def test_rejects_unusable_input(self) -> None:
        for width, height in ((0, 10), (10, 0), (-1, 10)):
            with self.assertRaises(ValueError):
                normalized_rect_to_pixels((0, 0, 1, 1), width, height)
        with self.assertRaises(ValueError):
            normalized_rect_to_pixels((float("nan"), 0, 1, 1), 10, 10)
        with self.assertRaises(ValueError):
            normalized_rect_to_pixels((0, 0, 1), 10, 10)
        with self.assertRaises((TypeError, ValueError)):
            normalized_rect_to_pixels(None, 10, 10)  # type: ignore[arg-type]


class ReadingOrderTests(unittest.TestCase):
    @staticmethod
    def order(boxes: list[TextBox]) -> list[str]:
        return [boxes[i].text for i in ocr._reading_order(boxes)]

    def test_rows_top_to_bottom_then_left_to_right(self) -> None:
        boxes = [box("c", 300, 100), box("a", 10, 10), box("d", 10, 100), box("b", 200, 10)]
        self.assertEqual(self.order(boxes), ["a", "b", "d", "c"])

    def test_jitter_within_a_row_does_not_reorder_neighbours(self) -> None:
        # Back, the page dots and Next share a row, but their boxes differ by a few pixels in y and height.
        boxes = [box("Next", 892, 694, 38, 12), box("dots", 420, 696, 190, 8), box("Back", 100, 692, 34, 14)]
        self.assertEqual(self.order(boxes), ["Back", "dots", "Next"])

    def test_two_columns_interleave_row_by_row(self) -> None:
        boxes = [box("R2", 500, 100), box("L1", 10, 10), box("R1", 500, 12), box("L2", 10, 98)]
        self.assertEqual(self.order(boxes), ["L1", "R1", "L2", "R2"])

    def test_a_tall_box_shares_a_row_with_small_text_beside_it(self) -> None:
        boxes = [box("small", 300, 14, 60, 10), box("Title", 10, 4, 120, 30), box("below", 10, 80)]
        self.assertEqual(self.order(boxes), ["Title", "small", "below"])

    def test_degenerate_inputs(self) -> None:
        self.assertEqual(ocr._reading_order([]), [])
        self.assertEqual(ocr._reading_order([box("only")]), [0])
        self.assertEqual(self.order([box("a"), box("b")]), ["a", "b"])  # identical geometry keeps input order


class FindInBoxesTests(unittest.TestCase):
    def test_equal_line_beats_substring_in_reading_order(self) -> None:
        boxes = [
            box("Save As" + ELLIPSIS, 10, 10),
            box("Please save your work", 10, 90),
            box("Save", 10, 50),
        ]
        found = find_in_boxes(boxes, "save")
        self.assertEqual(texts(found), ["Save", "Save As" + ELLIPSIS, "Please save your work"])

    def test_ties_follow_reading_order_not_list_order(self) -> None:
        later, earlier = box("Save As", 10, 200), box("Save All", 10, 20)
        self.assertEqual(find_in_boxes([later, earlier], "save"), [earlier, later])
        self.assertEqual(find_in_boxes([earlier, later], "save"), [earlier, later])

    def test_whole_word_hits_come_before_hits_inside_a_longer_word(self) -> None:
        boxes = [box("Reopen", 10, 10), box("Open file", 10, 50), box("Opened", 10, 90), box("Nextcloud", 10, 130)]
        self.assertEqual(texts(find_in_boxes(boxes, "open")), ["Open file", "Reopen", "Opened"])
        self.assertEqual(texts(find_in_boxes([box("Nextcloud", 10, 10), box("Next >", 10, 50)], "next")), ["Next >", "Nextcloud"])

    def test_exact_keeps_only_equal_lines_and_never_goes_fuzzy(self) -> None:
        boxes = [box("Save", 10, 10), box("Save As", 10, 50), box("Cancle", 10, 90)]
        self.assertEqual(texts(find_in_boxes(boxes, "save", exact=True)), ["Save"])
        self.assertEqual(find_in_boxes(boxes, "Cancel", exact=True), [])

    def test_case_insensitive_by_default(self) -> None:
        boxes = [box("SAVE"), box("Cancel", y=40)]
        self.assertEqual(texts(find_in_boxes(boxes, "Save")), ["SAVE"])

    def test_case_sensitive_tells_case_apart_even_for_fuzzy(self) -> None:
        boxes = [box("Save"), box("Cancel", y=40)]
        self.assertEqual(find_in_boxes(boxes, "save", case_sensitive=True), [])
        self.assertEqual(find_in_boxes(boxes, "cancel", case_sensitive=True), [])  # case-only, not a typo
        self.assertEqual(texts(find_in_boxes(boxes, "Cancel", case_sensitive=True)), ["Cancel"])
        self.assertEqual(texts(find_in_boxes(boxes, "Cancle", case_sensitive=True)), ["Cancel"])

    def test_typography_is_ignored_on_both_sides(self) -> None:
        ellipsis_line = box("Save As" + ELLIPSIS)
        self.assertEqual(find_in_boxes([ellipsis_line], "Save As..."), [ellipsis_line])
        self.assertEqual(find_in_boxes([ellipsis_line], "  save   as" + ELLIPSIS + " "), [ellipsis_line])
        apostrophe = box("Don't save")
        self.assertEqual(find_in_boxes([apostrophe], "Don\N{RIGHT SINGLE QUOTATION MARK}t save"), [apostrophe])

    def test_cyrillic_lookalike_reading_still_matches(self) -> None:
        misread = box(CYRILLIC_TYPE + " of installation")
        self.assertEqual(find_in_boxes([misread], "Type of installation"), [misread])
        self.assertEqual(find_in_boxes([misread], "type"), [misread])

    def test_fuzzy_fallback_when_nothing_contains_the_query(self) -> None:
        boxes = [box("Cancel", 10, 10), box("Back", 10, 50)]
        self.assertEqual(texts(find_in_boxes(boxes, "Cancle")), ["Cancel"])
        self.assertEqual(find_in_boxes(boxes, "Cnl"), [])
        self.assertEqual(find_in_boxes(boxes, "Nonexistent phrase"), [])

    def test_fuzzy_matches_are_listed_most_similar_first(self) -> None:
        boxes = [box("Instaal", 10, 10), box("Instal", 10, 100), box("Unrelated", 10, 150)]
        self.assertEqual(texts(find_in_boxes(boxes, "install")), ["Instal", "Instaal"])

    def test_fuzzy_is_not_used_when_something_contains_the_query(self) -> None:
        boxes = [box("Save As", 10, 10), box("Sve", 10, 50)]
        self.assertEqual(texts(find_in_boxes(boxes, "save")), ["Save As"])

    def test_returns_the_same_boxes_and_leaves_the_input_alone(self) -> None:
        boxes = [box("b", 0, 20), box("a", 0, 10)]
        snapshot = list(boxes)
        found = find_in_boxes(boxes, "a")
        self.assertIs(found[0], boxes[1])
        self.assertEqual(boxes, snapshot)

    def test_words_of_scripts_without_spaces_are_not_demoted(self) -> None:
        self.assertTrue(ocr._is_whole_word("\N{CJK UNIFIED IDEOGRAPH-70B9}", "\N{CJK UNIFIED IDEOGRAPH-6309}", "\N{CJK UNIFIED IDEOGRAPH-4FDD}"))
        self.assertFalse(ocr._is_whole_word("x", " ", "next"))
        self.assertTrue(ocr._is_whole_word(" ", ">", "next"))
        self.assertTrue(ocr._is_whole_word("", "", "next"))
        self.assertFalse(ocr._is_whole_word("", "_", "next"))

    def test_no_boxes_no_matches(self) -> None:
        self.assertEqual(find_in_boxes([], "anything"), [])

    def test_rejects_queries_with_nothing_to_find(self) -> None:
        for query in ("", "   ", "\N{ZERO WIDTH SPACE}", "\t\n"):
            with self.assertRaises(ValueError, msg=repr(query)):
                find_in_boxes([box("x")], query)
        with self.assertRaises(ValueError):
            find_in_boxes([box("x")], "a" * (ocr.MAX_QUERY_CHARS + 1))
        with self.assertRaises(TypeError):
            find_in_boxes([box("x")], None)  # type: ignore[arg-type]


class ArgumentValidationTests(unittest.TestCase):
    """Bad arguments are refused before any process is started."""

    def setUp(self) -> None:
        patcher = patch.object(ocr, "_run_script", AsyncMock(side_effect=AssertionError("must not start a process")))
        self.run_script = patcher.start()
        self.addCleanup(patcher.stop)

    def test_image_must_be_non_empty_bytes(self) -> None:
        with self.assertRaises(ValueError):
            asyncio.run(recognize_text(b""))
        for bad in ("a string", None, 5, [1, 2]):
            with self.assertRaises(TypeError, msg=repr(bad)):
                asyncio.run(recognize_text(bad))  # type: ignore[arg-type]
        with patch.object(ocr, "MAX_IMAGE_BYTES", 10):
            with self.assertRaises(ValueError):
                asyncio.run(recognize_text(b"x" * 11))
        self.run_script.assert_not_called()

    def test_timeout_must_be_positive(self) -> None:
        for bad in (0, -1, float("nan"), True, "3"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                asyncio.run(recognize_text(b"img", timeout=bad))  # type: ignore[arg-type]
        self.run_script.assert_not_called()

    def test_languages_are_validated(self) -> None:
        with self.assertRaises(TypeError):
            asyncio.run(recognize_text(b"img", languages="en-US"))  # type: ignore[arg-type]
        for bad in (["en-US", 5], ["not a tag!"], [""], ["e"], ["en-US-"], ["en"] * (ocr.MAX_LANGUAGES + 1)):
            with self.assertRaises(ValueError, msg=repr(bad)):
                asyncio.run(recognize_text(b"img", languages=bad))  # type: ignore[arg-type]
        self.run_script.assert_not_called()

    def test_locate_refuses_unusable_queries(self) -> None:
        for bad in ("", "   ", "\N{ZERO WIDTH SPACE}"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                asyncio.run(locate_text(b"img", bad))
        with self.assertRaises(ValueError):
            asyncio.run(locate_text(b"img", "x" * (ocr.MAX_QUERY_CHARS + 1)))
        with self.assertRaises(TypeError):
            asyncio.run(locate_text(b"img", None))  # type: ignore[arg-type]
        self.run_script.assert_not_called()

    def test_without_macos_it_is_unavailable_not_a_crash(self) -> None:
        patch.stopall()  # use the real _run_script, which is where the platform check lives
        with patch.object(ocr, "_osascript_path", return_value=None):
            with self.assertRaises(OcrUnavailableError) as caught:
                asyncio.run(recognize_text(b"img"))
            self.assertIn("macOS", str(caught.exception))
            self.assertNotIsInstance(caught.exception, TimeoutError)
            with self.assertRaises(OcrUnavailableError):
                asyncio.run(locate_text(b"img", "Save"))

    def test_osascript_is_only_looked_for_on_macos(self) -> None:
        with patch.object(ocr.sys, "platform", "linux"):
            self.assertIsNone(ocr._osascript_path())


class CannedDocumentTests(unittest.TestCase):
    """Everything between the script's JSON document and the TextBoxes callers get."""

    def recognize(self, document: dict, **kwargs) -> list[TextBox]:
        with patch.object(ocr, "_run_script", AsyncMock(return_value=document)):
            return asyncio.run(recognize_text(b"img", **kwargs))

    def locate(self, document: dict, query: str, **kwargs) -> list[TextBox]:
        with patch.object(ocr, "_run_script", AsyncMock(return_value=document)):
            return asyncio.run(locate_text(b"img", query, **kwargs))

    def test_boxes_are_pixels_with_the_origin_top_left(self) -> None:
        document = {"w": 1024, "h": 768, "lines": [line("Next", 892, 694, 38, 12), line("Back", 100, 692, 34, 14)]}
        found = self.recognize(document)
        self.assertEqual(
            [b.to_dict() for b in found],
            [
                {"text": "Back", "confidence": 1.0, "box": [100, 692, 34, 14], "center": [117, 699]},
                {"text": "Next", "confidence": 1.0, "box": [892, 694, 38, 12], "center": [911, 700]},
            ],
        )

    def test_size_comes_from_the_script_not_from_the_caller(self) -> None:
        document = {"w": 640, "h": 480, "lines": [line("Next", 556, 432, 24, 10, width=640, height=480)]}
        self.assertEqual(self.recognize(document)[0].to_dict()["box"], [556, 432, 24, 10])

    def test_lines_come_back_in_reading_order(self) -> None:
        document = {
            "w": 1024,
            "h": 768,
            "lines": [
                line("Next", 892, 694, 38, 12),
                line("Password", 457, 409, 68, 16),
                line("Create your account", 445, 75, 136, 19),
                line("Show", 800, 410, 62, 14),
                line("Back", 100, 692, 34, 14),
            ],
        }
        self.assertEqual(texts(self.recognize(document)), ["Create your account", "Password", "Show", "Back", "Next"])

    def test_blank_and_malformed_entries_are_skipped(self) -> None:
        good = line("ok", 10, 10, 20, 10)
        document = {
            "w": 1024,
            "h": 768,
            "lines": [
                line("   ", 10, 30, 20, 10),
                {"t": "no rect", "c": 1.0},
                {"t": "short rect", "c": 1.0, "r": [0.1, 0.1, 0.1]},
                {"t": "nan rect", "c": 1.0, "r": [float("nan"), 0, 0.1, 0.1]},
                {"t": "no score", "c": None, "r": good["r"]},
                {"t": 5, "c": 1.0, "r": good["r"]},
                "not a dict",
                None,
                good,
            ],
        }
        self.assertEqual(texts(self.recognize(document)), ["ok"])

    def test_confidence_is_clamped_and_rounded(self) -> None:
        document = {
            "w": 1024,
            "h": 768,
            "lines": [
                line("a", 10, 10, 20, 10, conf=0.123456),
                line("b", 10, 40, 20, 10, conf=7),
                line("c", 10, 70, 20, 10, conf=-2),
                line("d", 10, 100, 20, 10, conf=float("inf")),
            ],
        }
        self.assertEqual([b.confidence for b in self.recognize(document)], [0.123, 1.0, 0.0, 0.0])

    def test_text_is_returned_as_recognised(self) -> None:
        document = {"w": 1024, "h": 768, "lines": [line("  Save As" + ELLIPSIS + " ", 10, 10, 90, 12)]}
        self.assertEqual(self.recognize(document)[0].text, "Save As" + ELLIPSIS)

    def test_empty_screen_is_an_empty_list(self) -> None:
        self.assertEqual(self.recognize({"w": 100, "h": 100, "lines": []}), [])
        self.assertEqual(self.recognize({"w": 100, "h": 100}), [])

    def test_a_document_without_an_image_size_is_an_error(self) -> None:
        for document in ({"lines": []}, {"w": 0, "h": 10}, {"w": "wide", "h": 10}, {"w": None, "h": None}):
            with self.assertRaises(OcrUnavailableError, msg=repr(document)):
                self.recognize(document)

    def test_locate_ranks_equal_line_then_whole_word_then_mid_word(self) -> None:
        document = {
            "w": 1024,
            "h": 768,
            "lines": [
                line("Nextcloud", 10, 10, 90, 14),
                line("Click Next to continue", 10, 40, 200, 14),
                line("Next", 10, 70, 40, 14),
                line("Next >", 10, 100, 50, 14),
            ],
            "matches": [
                match(0, "Next", 10, 10, 36, 14, after="c"),
                match(1, "Next", 60, 40, 36, 14, before=" ", after=" "),
                match(2, "Next", 10, 70, 40, 14),
                match(3, "Next", 10, 100, 36, 14, after=" "),
            ],
        }
        found = self.locate(document, "next")
        self.assertEqual([b.to_dict()["box"] for b in found], [[10, 70, 40, 14], [60, 40, 36, 14], [10, 100, 36, 14], [10, 10, 36, 14]])
        self.assertEqual(texts(found), ["Next"] * 4)

    def test_locate_boxes_cover_the_matched_characters_not_the_line(self) -> None:
        document = {
            "w": 1024,
            "h": 768,
            "lines": [line("Save As...", 40, 36, 117, 24)],
            "matches": [match(0, "Save", 40, 36, 62, 24, after=" ")],
        }
        (found,) = self.locate(document, "Save")
        self.assertEqual((found.text, found.x, found.width), ("Save", 40, 62))

    def test_locate_ties_follow_reading_order_not_script_order(self) -> None:
        document = {
            "w": 1024,
            "h": 768,
            "lines": [line("Save All", 10, 200, 60, 14), line("Save As", 10, 20, 60, 14)],
            "matches": [
                match(0, "Save", 10, 200, 30, 14, after=" "),
                match(1, "Save", 10, 20, 30, 14, after=" "),
            ],
        }
        self.assertEqual([b.y for b in self.locate(document, "save")], [20, 200])

    def test_locate_within_one_line_goes_left_to_right(self) -> None:
        document = {
            "w": 1024,
            "h": 768,
            "lines": [line("go go go", 10, 20, 90, 14)],
            "matches": [
                match(0, "go", 70, 20, 25, 14, before=" "),
                match(0, "go", 10, 20, 25, 14, after=" "),
                match(0, "go", 40, 20, 25, 14, before=" ", after=" "),
            ],
        }
        self.assertEqual([b.x for b in self.locate(document, "go")], [10, 40, 70])

    def test_a_later_transcription_ranks_after_first_choices_of_its_tier(self) -> None:
        document = {
            "w": 1024,
            "h": 768,
            "lines": [line("Sove", 10, 10, 40, 14), line("Save", 10, 50, 40, 14)],
            "matches": [
                match(0, "Save", 10, 10, 40, 14, candidate=1),
                match(1, "Save", 10, 50, 40, 14),
            ],
        }
        self.assertEqual([b.y for b in self.locate(document, "Save")], [50, 10])

    def test_locate_exact_drops_partial_line_matches(self) -> None:
        document = {
            "w": 1024,
            "h": 768,
            "lines": [line("Save As", 10, 10, 60, 14), line("Save", 10, 50, 40, 14)],
            "matches": [match(0, "Save", 10, 10, 30, 14, after=" "), match(1, "Save", 10, 50, 40, 14)],
        }
        self.assertEqual([b.y for b in self.locate(document, "Save", exact=True)], [50])

    def test_locate_falls_back_to_fuzzy_whole_lines_when_the_script_found_nothing(self) -> None:
        document = {"w": 1024, "h": 768, "lines": [line("Cancel", 40, 96, 88, 25), line("Back", 10, 300, 30, 12)], "matches": []}
        found = self.locate(document, "Cancle")
        self.assertEqual([b.to_dict()["box"] for b in found], [[40, 96, 88, 25]])
        self.assertEqual(texts(found), ["Cancel"])
        self.assertEqual(self.locate(document, "Cancle", exact=True), [])
        self.assertEqual(self.locate(document, "something else entirely"), [])

    def test_locate_fallback_also_catches_what_the_script_missed(self) -> None:
        # If the script's and Python's normalisation ever disagreed, the whole-line match still comes back.
        document = {"w": 1024, "h": 768, "lines": [line("Save As", 10, 10, 60, 14)], "matches": []}
        self.assertEqual(texts(self.locate(document, "save")), ["Save As"])

    def test_locate_ignores_matches_it_cannot_place(self) -> None:
        document = {
            "w": 1024,
            "h": 768,
            "lines": [line("Save", 10, 10, 40, 14)],
            "matches": [
                match(7, "Save", 10, 10, 40, 14),
                match(-1, "Save", 10, 10, 40, 14),
                {"i": 0, "t": "Save", "c": 1.0, "r": [0.1, 0.1, 0.1, 0.1]},
                {"i": 0, "k": 0, "t": "", "c": 1.0, "r": [0.1, 0.1, 0.1, 0.1], "b": "", "a": ""},
                "junk",
                match(0, "Save", 10, 10, 40, 14),
            ],
        }
        self.assertEqual(len(self.locate(document, "Save")), 1)


class FakeOsascript:
    """Stands in for /usr/bin/osascript: records how it was called, then plays back a canned behaviour."""

    BODY = r'''
import hashlib, json, os, signal, sys, time

here = os.path.dirname(os.path.abspath(__file__))
behaviour = json.load(open(os.path.join(here, "behaviour.json")))
argv = sys.argv[1:]
record = {"argv": argv}
if "--" in argv:
    rest = argv[argv.index("--") + 1:]
    if len(rest) >= 2:
        image = rest[0]
        record["image_exists"] = os.path.exists(image)
        if record["image_exists"]:
            record["image_mode"] = os.stat(image).st_mode & 0o777
            record["dir_mode"] = os.stat(os.path.dirname(image)).st_mode & 0o777
            record["image_sha256"] = hashlib.sha256(open(image, "rb").read()).hexdigest()
with open(os.path.join(here, "record.json"), "w") as handle:
    json.dump(record, handle)
with open(os.path.join(here, "pid"), "w") as handle:
    handle.write(str(os.getpid()))
action = behaviour.get("action", "print")
if action == "sleep":
    time.sleep(60)
elif action == "kill":
    os.kill(os.getpid(), signal.SIGKILL)
    time.sleep(5)
sys.stderr.write(behaviour.get("stderr", ""))
sys.stdout.write(behaviour.get("stdout", ""))
sys.stdout.flush()
sys.exit(behaviour.get("exit", 0))
'''

    def __init__(self, directory: Path, **behaviour) -> None:
        self.directory = directory
        (directory / "behaviour.json").write_text(json.dumps(behaviour))
        (directory / "fake.py").write_text(self.BODY)
        self.path = directory / "osascript"
        self.path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{directory / "fake.py"}" "$@"\n')
        self.path.chmod(0o755)

    def record(self) -> dict:
        return json.loads((self.directory / "record.json").read_text())

    def options(self) -> dict:
        return json.loads(self.record()["argv"][-1])

    def pid(self) -> int:
        return int(self.directory.joinpath("pid").read_text())


def process_is_gone(pid: int, wait: float = 3.0) -> bool:
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


EMPTY_DOCUMENT = json.dumps({"w": 100, "h": 50, "lines": [], "matches": []})


@unittest.skipIf(os.name == "nt", "needs /bin/sh")
class SubprocessContractTests(unittest.TestCase):
    """How the module drives osascript, checked against a fake one so it runs on any host."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def fake(self, **behaviour) -> FakeOsascript:
        behaviour.setdefault("stdout", EMPTY_DOCUMENT)
        fake = FakeOsascript(self.directory, **behaviour)
        patcher = patch.object(ocr, "_osascript_path", return_value=str(fake.path))
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def test_the_image_travels_in_a_private_temp_file_and_the_script_is_constant(self) -> None:
        fake = self.fake()
        image = b"\x89PNG\r\n\x1a\n" + os.urandom(64)
        self.assertEqual(asyncio.run(recognize_text(image)), [])

        record = fake.record()
        argv = record["argv"]
        self.assertEqual(argv[:3], ["-l", "JavaScript", "-e"])
        self.assertEqual(argv[3], ocr._JXA_SCRIPT)
        self.assertEqual(argv[4], "--")  # whatever follows is data, never an osascript option
        self.assertEqual(len(argv), 7)
        image_path = Path(argv[5])
        self.assertTrue(image_path.is_absolute())
        self.assertTrue(record["image_exists"])
        self.assertEqual(record["image_mode"], 0o600)
        self.assertEqual(record["dir_mode"], 0o700)
        self.assertEqual(record["image_sha256"], hashlib.sha256(image).hexdigest())
        self.assertFalse(image_path.parent.exists(), "the temporary directory must be removed afterwards")

    def test_the_query_is_data_never_part_of_the_script(self) -> None:
        fake = self.fake()
        nasty = "\"); $.system('touch /tmp/pwned'); //\n'\\ \x00 `$(id)` " + "\N{CJK UNIFIED IDEOGRAPH-4FDD}"
        self.assertEqual(asyncio.run(locate_text(b"img", nasty)), [])

        argv = fake.record()["argv"]
        self.assertEqual(argv[3], ocr._JXA_SCRIPT)
        self.assertNotIn("pwned", argv[3])
        self.assertTrue(argv[6].isascii())  # survives any locale, and NUL cannot reach exec
        self.assertEqual(json.loads(argv[6])["query"], nasty)

    def test_options_describe_the_request(self) -> None:
        fake = self.fake()
        asyncio.run(recognize_text(b"img", languages=["en_US", "fr"], accurate=False))
        options = fake.options()
        self.assertEqual(options["mode"], "recognize")
        self.assertIs(options["accurate"], False)
        self.assertEqual(options["languages"], ["en-US", "fr"])
        self.assertEqual(options["fold"], ocr._FOLD)  # the script folds with the very table Python uses
        self.assertEqual(options["casefold"], ocr._CASEFOLD_EXTRA)
        self.assertEqual(options["upscaleBelow"], ocr.UPSCALE_BELOW)
        self.assertEqual(options["limits"], {"pixels": ocr.MAX_PIXELS, "lines": ocr.MAX_LINES, "matches": ocr.MAX_MATCHES})

        asyncio.run(locate_text(b"img", "Save", exact=True, case_sensitive=True))
        options = fake.options()
        self.assertEqual(options["mode"], "locate")
        self.assertIs(options["accurate"], True)
        self.assertIsNone(options["languages"])
        self.assertIs(options["exact"], True)
        self.assertIs(options["caseSensitive"], True)
        self.assertEqual(options["fold"], ocr._FOLD)

    def test_every_call_gets_a_fresh_directory(self) -> None:
        fake = self.fake()
        asyncio.run(recognize_text(b"one"))
        first = fake.record()["argv"][5]
        asyncio.run(recognize_text(b"two"))
        second = fake.record()["argv"][5]
        self.assertNotEqual(os.path.dirname(first), os.path.dirname(second))

    def test_script_reported_errors_are_mapped_to_exceptions(self) -> None:
        cases = [
            ({"error": "the data is not an image", "kind": "image"}, ValueError),
            ({"error": "unsupported recognition language xx", "kind": "language"}, ValueError),
            ({"error": "no visible characters", "kind": "argument"}, ValueError),
            ({"error": "The image is not valid", "kind": "vision", "code": 13}, ValueError),
            ({"error": "model missing", "kind": "vision", "code": 9}, OcrUnavailableError),
            ({"error": "boom", "kind": "internal"}, OcrUnavailableError),
        ]
        for document, expected in cases:
            self.fake(stdout=json.dumps(document))
            with self.assertRaises(expected, msg=repr(document)) as caught:
                asyncio.run(recognize_text(b"img"))
            self.assertIn(document["error"], str(caught.exception))
            if expected is ValueError:
                self.assertNotIsInstance(caught.exception, OcrUnavailableError)
            patch.stopall()

    def test_a_failing_osascript_reports_its_stderr(self) -> None:
        self.fake(stdout="", stderr="execution error: something\nwent wrong (-2700)\n", exit=3)
        with self.assertRaises(OcrUnavailableError) as caught:
            asyncio.run(recognize_text(b"img"))
        self.assertIn("exit code 3", str(caught.exception))
        self.assertIn("something went wrong", str(caught.exception))

    def test_a_crashing_osascript_is_named(self) -> None:
        self.fake(action="kill")
        with self.assertRaises(OcrUnavailableError) as caught:
            asyncio.run(recognize_text(b"img"))
        self.assertIn("crashed", str(caught.exception))
        self.assertIn("SIGKILL", str(caught.exception))

    def test_unreadable_output_is_reported_not_swallowed(self) -> None:
        for stdout in ("not json at all", "", "[]", '"a string"', "{broken"):
            self.fake(stdout=stdout, stderr="some diagnostics")
            with self.assertRaises(OcrUnavailableError, msg=repr(stdout)):
                asyncio.run(recognize_text(b"img"))
            patch.stopall()

    def test_a_stray_line_before_the_document_is_tolerated(self) -> None:
        document = {"w": 1024, "h": 768, "lines": [line("Next", 892, 694, 38, 12)]}
        self.fake(stdout="warning: something noisy\n" + json.dumps(document) + "\n")
        self.assertEqual(texts(asyncio.run(recognize_text(b"img"))), ["Next"])

    def test_missing_executable_is_unavailable(self) -> None:
        with patch.object(ocr, "_osascript_path", return_value=str(self.directory / "does-not-exist")):
            with self.assertRaises(OcrUnavailableError) as caught:
                asyncio.run(recognize_text(b"img"))
        self.assertIn("osascript", str(caught.exception))

    def test_timeout_kills_the_process_and_removes_the_image(self) -> None:
        fake = self.fake(action="sleep")
        started = time.monotonic()
        with self.assertRaises(OcrTimeoutError) as caught:
            asyncio.run(recognize_text(b"img", timeout=1.5))
        self.assertLess(time.monotonic() - started, 10)
        self.assertIsInstance(caught.exception, TimeoutError)
        self.assertIsInstance(caught.exception, OcrUnavailableError)
        self.assertIn("1.5s", str(caught.exception))
        self.assertTrue(process_is_gone(fake.pid()), "the osascript process must not outlive the call")
        self.assertFalse(Path(fake.record()["argv"][5]).parent.exists())

    def test_cancellation_kills_the_process_and_removes_the_image(self) -> None:
        fake = self.fake(action="sleep")

        async def scenario() -> None:
            task = asyncio.ensure_future(recognize_text(b"img", timeout=60))
            for _ in range(200):
                if (self.directory / "pid").exists() and (self.directory / "record.json").exists():
                    break
                await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(scenario())
        self.assertTrue(process_is_gone(fake.pid()))
        self.assertFalse(Path(fake.record()["argv"][5]).parent.exists())

    def test_concurrent_calls_do_not_interfere(self) -> None:
        self.fake(stdout=json.dumps({"w": 1024, "h": 768, "lines": [line("Next", 892, 694, 38, 12)]}))

        async def scenario() -> list[list[TextBox]]:
            return await asyncio.gather(*(recognize_text(b"img%d" % i) for i in range(4)))

        for result in asyncio.run(scenario()):
            self.assertEqual(texts(result), ["Next"])


# -- real Vision, macOS only ---------------------------------------------------------------------------

# Draws text into a bitmap with AppKit so the tests have images whose content and layout they know.
# spec: {w, h, bg:[r,g,b], fg:[r,g,b], format?, items:[{text,x,y,size}], measure?:[{text,size}]}; x and y are the
# top-left of each line in pixels. Prints the laid-out size of every item.
RENDER_SCRIPT = r"""
ObjC.import('AppKit');
ObjC.import('Foundation');

function run(argv) {
  var spec = JSON.parse(argv[1]);
  var rep = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
      null, spec.w, spec.h, 8, 4, true, false, $.NSCalibratedRGBColorSpace, 0, 0);
  $.NSGraphicsContext.saveGraphicsState;
  $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(rep));
  var bg = spec.bg, fg = spec.fg;
  $.NSColor.colorWithCalibratedRedGreenBlueAlpha(bg[0] / 255, bg[1] / 255, bg[2] / 255, 1).setFill;
  $.NSBezierPath.fillRect($.NSMakeRect(0, 0, spec.w, spec.h));
  var ink = $.NSColor.colorWithCalibratedRedGreenBlueAlpha(fg[0] / 255, fg[1] / 255, fg[2] / 255, 1);
  function attributes(size) {
    return $.NSDictionary.dictionaryWithObjectsForKeys(
        $([$.NSFont.systemFontOfSize(size), ink]), $([$.NSFontAttributeName, $.NSForegroundColorAttributeName]));
  }
  var items = (spec.items || []).map(function (item) {
    var attrs = attributes(item.size), text = $.NSString.stringWithString(item.text);
    var size = text.sizeWithAttributes(attrs);
    text.drawAtPointWithAttributes($.NSMakePoint(item.x, spec.h - item.y - Number(size.height)), attrs);
    return {x: item.x, y: item.y, w: Number(size.width), h: Number(size.height)};
  });
  var measured = (spec.measure || []).map(function (item) {
    var size = $.NSString.stringWithString(item.text).sizeWithAttributes(attributes(item.size));
    return {w: Number(size.width), h: Number(size.height)};
  });
  $.NSGraphicsContext.restoreGraphicsState;
  var kind = spec.format === 'jpeg' ? $.NSBitmapImageFileTypeJPEG : $.NSBitmapImageFileTypePNG;
  rep.representationUsingTypeProperties(kind, $()).writeToFileAtomically($(argv[0]), true);
  return JSON.stringify({items: items, measured: measured});
}
"""


def render_image(spec: dict) -> tuple[bytes, dict]:
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "sample")
        result = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", RENDER_SCRIPT, "--", path, json.dumps(spec)],
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )
        if result.returncode != 0 or not os.path.exists(path):
            raise unittest.SkipTest(f"could not render a sample image: {result.stderr.strip()[:300]}")
        with open(path, "rb") as handle:
            return handle.read(), json.loads(result.stdout)


def tiny_png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)

    rows = b"".join(b"\x00" + b"\xff\xff\xff" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


@unittest.skipUnless(HAS_VISION_HOST, "needs macOS with osascript (Vision)")
class VisionIntegrationTests(unittest.TestCase):
    """The real thing: render known text, recognise it, check what comes back and where."""

    @classmethod
    def setUpClass(cls) -> None:
        ink, paper = [20, 20, 20], [255, 255, 255]
        cls.light_size = (640, 240)
        cls.light, rendered = render_image(
            {
                "w": 640, "h": 240, "bg": paper, "fg": ink,
                "items": [
                    {"text": "Save As" + ELLIPSIS, "x": 40, "y": 30, "size": 28},
                    {"text": "Cancel", "x": 40, "y": 90, "size": 28},
                    {"text": "Next", "x": 400, "y": 150, "size": 28},
                ],
                "measure": [{"text": "Save", "size": 28}, {"text": "Save As", "size": 28}],
            }
        )
        cls.light_items = rendered["items"]  # laid-out size and position of each line, in pixels
        cls.save_width = rendered["measured"][0]["w"]
        cls.small, rendered = render_image(
            {
                "w": 320, "h": 120, "bg": paper, "fg": ink,
                "items": [
                    {"text": "Save As" + ELLIPSIS, "x": 20, "y": 20, "size": 12},
                    {"text": "Cancel", "x": 20, "y": 60, "size": 12},
                    {"text": "Next", "x": 240, "y": 90, "size": 12},
                ],
            }
        )
        cls.small_items = rendered["items"]
        cls.dark, _ = render_image(
            {
                "w": 640, "h": 160, "bg": [38, 38, 40], "fg": [225, 225, 225],
                "items": [
                    {"text": "Install Ubuntu", "x": 40, "y": 20, "size": 28},
                    {"text": "Try Ubuntu", "x": 40, "y": 80, "size": 28},
                ],
            }
        )
        cls.cjk, rendered = render_image(
            {
                "w": 640, "h": 120, "bg": paper, "fg": ink,
                "items": [{"text": SAVE_JA + "  " + CANCEL_JA, "x": 30, "y": 30, "size": 28}],
            }
        )
        cls.cjk_item = rendered["items"][0]
        cls.lookalike, _ = render_image(
            {
                "w": 640, "h": 120, "bg": paper, "fg": ink,
                "items": [{"text": CYRILLIC_TYPE + " of installation", "x": 30, "y": 30, "size": 28}],
            }
        )

    @staticmethod
    def run_async(coroutine):
        return asyncio.run(coroutine)

    def recognize(self, image: bytes, **kwargs) -> list[TextBox]:
        return self.run_async(recognize_text(image, timeout=VISION_TIMEOUT, **kwargs))

    def locate(self, image: bytes, query: str, **kwargs) -> list[TextBox]:
        return self.run_async(locate_text(image, query, timeout=VISION_TIMEOUT, **kwargs))

    def assertCenterNear(self, found: TextBox, expected: tuple[float, float], tolerance: float = 20) -> None:
        cx, cy = found.center
        self.assertLessEqual(abs(cx - expected[0]), tolerance, f"{found} is not near {expected}")
        self.assertLessEqual(abs(cy - expected[1]), tolerance, f"{found} is not near {expected}")

    def test_recognize_reads_the_lines_in_reading_order_with_pixel_boxes(self) -> None:
        found = self.recognize(self.light)
        normalized = [normalize_text(b.text) for b in found]
        self.assertEqual(len(found), 3, normalized)
        self.assertTrue(normalized[0].startswith("save as"), normalized)
        self.assertEqual(normalized[1:], ["cancel", "next"])
        width, height = self.light_size
        for result, item in zip(found, self.light_items):
            self.assertGreaterEqual(result.x, 0)
            self.assertGreaterEqual(result.y, 0)
            self.assertLessEqual(result.x + result.width, width)
            self.assertLessEqual(result.y + result.height, height)
            self.assertGreater(result.confidence, 0)
            self.assertLessEqual(result.confidence, 1)
            self.assertCenterNear(result, (item["x"] + item["w"] / 2, item["y"] + item["h"] / 2))

    def test_locate_boxes_only_the_matched_word_inside_a_longer_line(self) -> None:
        (line_box,) = self.locate(self.light, "Save As")
        (word,) = self.locate(self.light, "Save")
        self.assertEqual(word.text, "Save")
        self.assertLess(word.width, 0.75 * line_box.width)
        self.assertLessEqual(abs(word.x - 40), 6)
        self.assertCenterNear(word, (40 + self.save_width / 2, 30 + self.light_items[0]["h"] / 2))
        (second,) = self.locate(self.light, "As")
        self.assertGreater(second.x, word.x + word.width - 6)
        self.assertLess(second.width, line_box.width)

    def test_locate_finds_the_button_to_click(self) -> None:
        (next_button,) = self.locate(self.light, "Next")
        item = self.light_items[2]
        self.assertCenterNear(next_button, (item["x"] + item["w"] / 2, item["y"] + item["h"] / 2))

    def test_equal_lines_give_the_same_box_as_recognition(self) -> None:
        recognized = {normalize_text(b.text): b for b in self.recognize(self.light)}
        (cancel,) = self.locate(self.light, "Cancel", exact=True)
        self.assertEqual(cancel, recognized["cancel"])
        self.assertEqual(self.locate(self.light, "Save", exact=True), [])

    def test_case_and_typography(self) -> None:
        self.assertEqual(len(self.locate(self.light, "next")), 1)
        self.assertEqual(len(self.locate(self.light, "Next", case_sensitive=True)), 1)
        self.assertEqual(self.locate(self.light, "next", case_sensitive=True), [])
        for query in ("Save As...", "Save As" + ELLIPSIS, "  save   as "):
            (found,) = self.locate(self.light, query)
            self.assertTrue(normalize_text(found.text).startswith("save as"), query)

    def test_a_misspelt_query_falls_back_to_the_whole_line(self) -> None:
        (cancel,) = self.locate(self.light, "Cancle")
        self.assertEqual(normalize_text(cancel.text), "cancel")
        self.assertEqual(self.locate(self.light, "Cancle", exact=True), [])

    def test_text_that_is_not_there_gives_nothing(self) -> None:
        self.assertEqual(self.locate(self.light, "Nonexistent phrase"), [])
        self.assertEqual(self.recognize(tiny_png(200, 100)), [])

    def test_dark_themes_are_read_too(self) -> None:
        self.assertEqual([normalize_text(b.text) for b in self.recognize(self.dark)], ["install ubuntu", "try ubuntu"])
        (found,) = self.locate(self.dark, "Try")
        self.assertEqual(found.text, "Try")

    def test_small_images_are_enlarged_but_boxes_stay_in_original_pixels(self) -> None:
        self.assertLess(min(320, 120), ocr.UPSCALE_BELOW)
        (next_button,) = self.locate(self.small, "Next")
        item = self.small_items[2]
        self.assertCenterNear(next_button, (item["x"] + item["w"] / 2, item["y"] + item["h"] / 2), tolerance=10)
        self.assertLessEqual(next_button.x + next_button.width, 320)
        self.assertLessEqual(next_button.y + next_button.height, 120)
        with patch.object(ocr, "UPSCALE_BELOW", 0):  # off: same answer for text this size, same coordinate space
            (plain,) = self.locate(self.small, "Next")
        self.assertCenterNear(plain, next_button.center, tolerance=6)

    def test_text_too_small_for_plain_vision_is_read_thanks_to_the_enlargement(self) -> None:
        # At 8 px Vision, given this image as it is, reads "Sase Ar. Goncel" and finds nothing to click.
        image, rendered = render_image(
            {
                "w": 640, "h": 60, "bg": [255, 255, 255], "fg": [20, 20, 20],
                "items": [{"text": "Save As" + ELLIPSIS + "  Cancel  Next  Install Ubuntu", "x": 20, "y": 20, "size": 8}],
                "measure": [{"text": "Save As" + ELLIPSIS + "  ", "size": 8}, {"text": "Cancel", "size": 8}],
            }
        )
        item, (before, word) = rendered["items"][0], rendered["measured"]
        (found,) = self.locate(image, "Cancel")
        self.assertEqual(found.text, "Cancel")
        self.assertCenterNear(found, (item["x"] + before["w"] + word["w"] / 2, item["y"] + item["h"] / 2), tolerance=8)
        self.assertLess(found.width, 2 * word["w"])
        self.assertEqual(normalize_text(self.recognize(image)[0].text), "save as... cancel next install ubuntu")

    def test_enlarging_does_not_move_boxes(self) -> None:
        (plain,) = self.locate(self.light, "Next")
        with patch.object(ocr, "UPSCALE_BELOW", 10_000):  # enlarge even this 640x240 image
            (enlarged,) = self.locate(self.light, "Next")
        self.assertCenterNear(enlarged, plain.center, tolerance=5)
        self.assertLessEqual(abs(enlarged.width - plain.width), 6)
        self.assertLessEqual(enlarged.x + enlarged.width, self.light_size[0])

    def test_script_output_is_pure_ascii_whatever_the_text(self) -> None:
        options = {
            "mode": "recognize", "accurate": True, "languages": None, "caseSensitive": False,
            "fold": ocr._FOLD, "casefold": ocr._CASEFOLD_EXTRA, "upscaleBelow": ocr.UPSCALE_BELOW,
            "limits": {"pixels": ocr.MAX_PIXELS, "lines": ocr.MAX_LINES, "matches": ocr.MAX_MATCHES},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "image")
            with open(path, "wb") as handle:
                handle.write(self.cjk)
            result = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", ocr._JXA_SCRIPT, "--", path, json.dumps(options)],
                capture_output=True,
                timeout=VISION_TIMEOUT,
                env={"PATH": os.environ.get("PATH", ""), "LC_ALL": "C", "LANG": "C"},
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.isascii(), result.stdout[:200])
        self.assertIn(SAVE_JA, json.loads(result.stdout)["lines"][0]["t"])  # escaped on the way, intact after

    def test_a_bare_c_locale_changes_nothing(self) -> None:
        # Daemons often run with no locale at all; query and results must still travel intact.
        with patch.dict(os.environ, {"LC_ALL": "C", "LANG": "C"}):
            (word,) = self.locate(self.cjk, SAVE_JA)
        self.assertEqual(word.text, SAVE_JA)

    def test_fast_mode_reads_large_text(self) -> None:
        found = self.recognize(self.light, accurate=False)
        self.assertIn("cancel", [normalize_text(b.text) for b in found])

    def test_languages(self) -> None:
        for languages in (["en-US"], ["en"], ["en_US"], ["de", "fr", "es"]):
            self.assertIn("cancel", [normalize_text(b.text) for b in self.recognize(self.light, languages=languages)], languages)
        with self.assertRaises(ValueError) as caught:
            self.recognize(self.light, languages=["xx-YY"])
        self.assertIn("en-US", str(caught.exception))  # it says what is supported
        with self.assertRaises(ValueError):
            self.recognize(self.light, languages=["ja-JP"], accurate=False)  # fast mode only does Latin scripts

    def test_japanese_is_found_with_automatic_language_detection(self) -> None:
        (word,) = self.locate(self.cjk, SAVE_JA)
        self.assertLess(word.center[0], self.cjk_item["x"] + self.cjk_item["w"] / 2)
        self.assertLess(word.width, self.cjk_item["w"])
        (cancel,) = self.locate(self.cjk, CANCEL_JA)
        self.assertGreater(cancel.x, word.x)
        self.assertGreater(cancel.center[0], word.center[0])

    def test_lookalike_letters_do_not_hide_a_label(self) -> None:
        (found,) = self.locate(self.lookalike, "Type of installation")
        self.assertEqual(normalize_text(found.text), "type of installation")
        (word,) = self.locate(self.lookalike, "Type")
        self.assertLess(word.width, found.width)

    def test_jpeg_and_png_both_work(self) -> None:
        jpeg, _ = render_image(
            {"w": 640, "h": 240, "bg": [255, 255, 255], "fg": [20, 20, 20], "format": "jpeg",
             "items": [{"text": "Cancel", "x": 40, "y": 90, "size": 28}]}
        )
        self.assertEqual(jpeg[:2], b"\xff\xd8")
        self.assertEqual(len(self.locate(jpeg, "Cancel")), 1)

    def test_images_that_cannot_be_read_are_a_value_error_not_a_crash(self) -> None:
        for bad in (b"definitely not an image", b"\x89PNG\r\n\x1a\n" + b"\x00" * 20, tiny_png(1, 1), tiny_png(2, 2), tiny_png(300, 2)):
            with self.assertRaises(ValueError, msg=bad[:12]):
                self.recognize(bad)
            with self.assertRaises(ValueError):
                self.locate(bad, "x")

    def test_the_query_is_never_executed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = os.path.join(directory, "pwned")
            query = "\"); $.NSFileManager.defaultManager.createFileAtPathContentsAttributes('%s', $(), $()); (\"" % marker
            self.assertEqual(self.locate(self.light, query), [])
            self.assertFalse(os.path.exists(marker))

    def test_a_timeout_stops_the_work(self) -> None:
        started = time.monotonic()
        with self.assertRaises(OcrTimeoutError):
            self.run_async(recognize_text(self.light, timeout=0.01))
        self.assertLess(time.monotonic() - started, 5)

    def test_concurrent_calls_agree(self) -> None:
        async def scenario() -> list[list[TextBox]]:
            return await asyncio.gather(
                recognize_text(self.light, timeout=VISION_TIMEOUT),
                recognize_text(self.light, timeout=VISION_TIMEOUT),
                locate_text(self.light, "Next", timeout=VISION_TIMEOUT),
            )

        first, second, third = self.run_async(scenario())
        self.assertEqual(first, second)
        self.assertEqual(third, [b for b in first if normalize_text(b.text) == "next"])

    def test_script_normalisation_matches_python(self) -> None:
        """The script folds text itself so it can map matches back to character ranges; it must agree with
        normalize_text, which ranks and falls back in Python."""

        samples = [
            "Save As" + ELLIPSIS,
            "  Don\N{RIGHT SINGLE QUOTATION MARK}t \t Save  ",
            CYRILLIC_TYPE + "   of installation",
            "Stra\N{LATIN SMALL LETTER SHARP S}e",
            "e\N{COMBINING ACUTE ACCENT}x",
            "\N{FULLWIDTH LATIN CAPITAL LETTER S}ave \N{LATIN SMALL LIGATURE FI}le",
            "a\N{ZERO WIDTH SPACE} \N{NO-BREAK SPACE} b \N{EN DASH} c",
            "\N{CJK UNIFIED IDEOGRAPH-4FDD}\N{CJK UNIFIED IDEOGRAPH-5B58}  x",
            "emoji \N{GRINNING FACE} here",
            "",
        ]
        head = ocr._JXA_SCRIPT[: ocr._JXA_SCRIPT.index("function main(argv)")]
        harness = head + (
            "\nfunction run(argv) {\n"
            "  var cfg = {fold: JSON.parse(argv[0]), casefold: JSON.parse(argv[1]), cs: argv[3] === 'cs'};\n"
            "  return emit(JSON.parse(argv[2]).map(function (s) { var n = normalize(s, cfg); return {t: n.t, from: n.from, to: n.to}; }));\n"
            "}\n"
        )
        for case_sensitive in (False, True):
            result = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", harness, "--", json.dumps(ocr._FOLD), json.dumps(ocr._CASEFOLD_EXTRA),
                 json.dumps(samples), "cs" if case_sensitive else "ci"],
                capture_output=True,
                encoding="utf-8",
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            for sample, produced in zip(samples, json.loads(result.stdout)):
                self.assertEqual(produced["t"], normalize_text(sample, case_sensitive=case_sensitive), repr(sample))
                units = len(produced["t"].encode("utf-16-le")) // 2  # the script indexes UTF-16 units
                self.assertEqual(len(produced["from"]), units)
                self.assertEqual(len(produced["to"]), units)
                utf16_length = len(sample.encode("utf-16-le")) // 2
                for start, end in zip(produced["from"], produced["to"]):
                    self.assertTrue(0 <= start < end <= utf16_length, (sample, start, end))
                self.assertEqual(produced["from"], sorted(produced["from"]))


if __name__ == "__main__":
    unittest.main()
