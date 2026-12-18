"""Locks the macOS window modifiers that shoved the sidebar under the title bar.

Hosting a SwiftUI hierarchy inside `swift test` segfaults on the macOS 26 CI
runner, so this checks the source. The sidebar list is sized to the column and
top-aligned, so a tall outline is not centered in the window and the first row
stays under the title bar. The detail toolbar background is visible so scrolled
rows do not show through the title. Safe-area ignores stay banned.
"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ROOT / "macos" / "Sources" / "ParallelsProMCP"


def _code(text: str) -> str:
    """Drop comments so the explanation of a forbidden modifier is not a use of it."""
    kept = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("//"):
            continue
        if "//" in line:
            line = line.split("//", 1)[0]
        kept.append(line)
    return "\n".join(kept)


class MacOSWindowLayoutTests(unittest.TestCase):
    def test_sources_do_not_drop_the_toolbar_safe_area(self) -> None:
        offenders = []
        for path in SOURCES.rglob("*.swift"):
            text = _code(path.read_text())
            for needle in (
                ".ignoresSafeArea",
                ".edgesIgnoringSafeArea",
                "fullSizeContentView",
                "titlebarAppearsTransparent",
                ".toolbar(removing: .sidebarToggle)",
                "BelowWindowChrome",
                "WindowChrome",
            ):
                if needle in text:
                    offenders.append(f"{path.relative_to(ROOT)} contains {needle}")
            if ".toolbarBackground(" in text and ".toolbarBackground(.visible, for: .windowToolbar)" not in text:
                offenders.append(f"{path.relative_to(ROOT)} contains a toolbar background other than .visible")
        self.assertEqual(offenders, [])

    def test_sidebar_list_is_not_shifted_up(self) -> None:
        sidebar = (SOURCES / "Views" / "SidebarView.swift").read_text()
        self.assertIn(".listStyle(.sidebar)", sidebar)
        self.assertNotIn(".offset(", sidebar)
        self.assertNotIn("contentMargins", sidebar)
        self.assertNotIn(".padding(.top, -", sidebar)

    def test_the_split_view_keeps_an_automatic_toolbar(self) -> None:
        root = _code((SOURCES / "Views" / "RootView.swift").read_text())
        self.assertIn(".toolbar { MainToolbar() }", root)
        self.assertIn("NavigationSplitView", root)
        self.assertIn(".toolbarBackground(.visible, for: .windowToolbar)", root)
        self.assertIn('.accessibilityLabel("Refresh")', root)
        self.assertIn('.accessibilityLabel(model.agentsPaused ? "Resume Agents" : "Pause Agents")', root)

    def test_the_sidebar_list_fills_the_column(self) -> None:
        sidebar = _code((SOURCES / "Views" / "SidebarView.swift").read_text())
        # containerRelativeFrame on the sidebar List crashed AppKit at launch
        # (NSWindow update-constraints loop via SplitViewChildController
        # didUpdateMinSize). Keep the measured window-slot frame instead.
        self.assertNotIn(".containerRelativeFrame(", sidebar)
        self.assertIn(".frame(maxHeight: .infinity)", sidebar)
        self.assertIn("windowContentHeight", sidebar)
        self.assertIn("idealHeight: windowContentHeight > 1 ? windowContentHeight : nil", sidebar)
        self.assertIn("alignment: .top", sidebar)
        self.assertIn(".safeAreaInset(edge: .bottom", sidebar)
        self.assertNotIn(".safeAreaInset(edge: .top", sidebar)
        self.assertNotIn("SidebarUnderTitlebar", sidebar)
        chrome = _code((SOURCES / "App" / "SidebarChrome.swift").read_text())
        self.assertNotIn(".safeAreaInset(", chrome)
        self.assertNotIn("deinit", chrome)
        self.assertNotIn("scrollWatch", chrome)
        self.assertNotIn("nonisolated(unsafe)", chrome)
        self.assertIn("VMBRIDGE_DEBUG_LAYOUT", chrome)
        self.assertIn("standardError", chrome)
        self.assertIn("sidebarHeight", chrome)
        self.assertIn("windowHeight", chrome)
        self.assertIn("slotHeight", chrome)
        self.assertIn("splitHeight <= windowHeight + 0.5", chrome)
        slot = chrome.split("static func columnSlot", 1)[1].split("}", 1)[0]
        self.assertNotIn("bounds", slot)
