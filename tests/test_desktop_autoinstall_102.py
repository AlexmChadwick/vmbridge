"""The Ubuntu Desktop installer's "Review your choices" page is accepted once, by its Install button."""

from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-desktop-ai-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import autoinstall  # noqa: E402
from parallels_mcp.computer import Geometry  # noqa: E402
from parallels_mcp.ocr import TextBox  # noqa: E402

UUID = "55555555-5555-5555-5555-555555555555"


def box(text, x, y, w=60, h=20):
    return TextBox(text=text, confidence=0.99, x=x, y=y, width=w, height=h)


REVIEW = [
    box("Ready to install", 460, 75), box("Review your choices", 450, 150), box("identity:", 465, 230),
    box("late-commands:", 465, 390), box("Back", 100, 690), box("Install", 880, 690),
]


class Computer:
    def __init__(self):
        self.clicks, self.typed, self.pressed = [], [], []

    async def screenshot(self, uuid, **kwargs):
        return SimpleNamespace(data=b"png", geometry=Geometry.fit(1024, 768, 10000, 10000))

    async def click(self, uuid, x, y, **kwargs):
        self.clicks.append((x, y))

    async def type_keys(self, uuid, text, **kwargs):
        self.typed.append(text)

    async def press(self, uuid, chords, **kwargs):
        self.pressed.append(chords)


def run(lines, computer):
    side = {"side_effect": lines} if lines and isinstance(lines[0], list) else {"return_value": lines}
    with mock.patch("parallels_mcp.ocr.recognize_text", mock.AsyncMock(**side)), \
            mock.patch("parallels_mcp.autoinstall.asyncio.sleep", mock.AsyncMock()):
        return asyncio.run(autoinstall.accept_confirmation(computer, UUID))


OVERVIEW = [box("Oct 31 13:50", 470, 8), box("Q Type to search", 374, 72)]


class DesktopReview(unittest.TestCase):
    def setUp(self):
        autoinstall.manifest(UUID).parent.mkdir(parents=True, exist_ok=True)
        autoinstall._save_record(UUID, {"device": "cdrom1"})

    def tearDown(self):
        autoinstall.manifest(UUID).unlink(missing_ok=True)

    def test_clicks_install_once(self):
        c = Computer()
        self.assertTrue(run(REVIEW, c))
        self.assertEqual(c.clicks, [(910, 700)])
        self.assertFalse(c.typed)
        self.assertTrue(autoinstall._record(UUID).get("confirmed"))
        c2 = Computer()
        self.assertFalse(run(REVIEW, c2))
        self.assertEqual(c2.clicks, [])

    def test_other_install_pages_are_not_clicked(self):
        c = Computer()
        lines = [box("Ready to install", 460, 75), box("Review your choices", 450, 150), box("Install", 880, 690)]
        self.assertFalse(run(lines, c))
        self.assertEqual(c.clicks, [])
        self.assertFalse(autoinstall._record(UUID).get("confirmed"))

    def test_review_without_button_does_nothing(self):
        c = Computer()
        self.assertFalse(run(REVIEW[:-1], c))
        self.assertEqual(c.clicks, [])
        self.assertFalse(autoinstall._record(UUID).get("confirmed"))

    def test_closes_activities_overview_then_clicks_install(self):
        c = Computer()
        self.assertTrue(run([OVERVIEW, REVIEW], c))
        self.assertEqual(c.pressed, [["Escape"]])
        self.assertEqual(c.clicks, [(910, 700)])

    def test_overview_alone_is_escaped_once_and_nothing_clicked(self):
        c = Computer()
        self.assertFalse(run([OVERVIEW, OVERVIEW], c))
        self.assertEqual(c.pressed, [["Escape"]])
        self.assertEqual(c.clicks, [])
        self.assertFalse(autoinstall._record(UUID).get("confirmed"))


if __name__ == "__main__":
    unittest.main()
