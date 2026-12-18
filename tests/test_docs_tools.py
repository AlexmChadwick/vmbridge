"""Documentation must list the same MCP tools as parallels_mcp.server."""

from __future__ import annotations

import asyncio
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_checker():
    path = ROOT / "scripts" / "check_docs_tools.py"
    spec = importlib.util.spec_from_file_location("check_docs_tools", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DocsToolsTests(unittest.TestCase):
    def test_registered_tools_match_canonical_markdown(self) -> None:
        checker = load_checker()
        live = asyncio.run(checker.registered_tools())
        text = (ROOT / "docs" / "MCP_TOOLS.md").read_text(encoding="utf-8")
        parsed = checker.parse_mcp_tools_md(text)
        errors = checker.diff_tools("docs/MCP_TOOLS.md", parsed, live)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_readme_and_site_list_every_tool(self) -> None:
        checker = load_checker()
        live_names = set(asyncio.run(checker.registered_tools()))
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        readme_names = checker.tool_names_in_text(checker.readme_tool_section(readme))
        site = (ROOT / "site" / "build_site.py").read_text(encoding="utf-8")
        site_names = checker.tool_names_in_text(checker.mcp_tools_site_section(site))
        readme_errors = checker.check_name_sets("README", readme_names, live_names)
        site_errors = checker.check_name_sets("site", site_names, live_names)
        out_path = ROOT / "site" / "out" / "docs" / "mcp-tools" / "index.md"
        out_names = checker.tool_names_in_text(out_path.read_text(encoding="utf-8"))
        out_errors = checker.check_name_sets("site/out mcp-tools", out_names, live_names)
        self.assertEqual(readme_errors + site_errors + out_errors, [], "\n".join(readme_errors + site_errors + out_errors))

    def test_site_out_mcp_index_matches_build_site(self) -> None:
        checker = load_checker()
        out_path = ROOT / "site" / "out" / "docs" / "mcp-tools" / "index.md"
        expected = checker._expected_site_mcp_index()
        self.assertEqual(out_path.read_text(encoding="utf-8"), expected)


    def test_checker_fails_when_a_tool_description_drifts(self) -> None:
        checker = load_checker()
        live = asyncio.run(checker.registered_tools())
        text = (ROOT / "docs" / "MCP_TOOLS.md").read_text(encoding="utf-8")
        parsed = checker.parse_mcp_tools_md(text)
        name = next(iter(live))
        parsed[name]["description"] = "This description is intentionally wrong."
        errors = checker.diff_tools("docs/MCP_TOOLS.md", parsed, live)
        self.assertTrue(any("description drifted" in item for item in errors), "\n".join(errors))

    def test_check_script_passes(self) -> None:
        checker = load_checker()
        code = asyncio.run(checker.run_check(write=False))
        self.assertEqual(code, 0, "run scripts/check_docs_tools.py --write if tool docs drifted")

    def test_user_facing_exact_outputs(self) -> None:
        checker = load_checker()
        cases = (
            ("[[x, y], \u2026]", "[[x, y], <point>]"),
            ('[{"host": \u2026, "guest": \u2026}]', '[{"host": <path>, "guest": <path>}]'),
            ('[{"guest": \u2026, "host": \u2026}]', '[{"guest": <path>, "host": <path>}]'),
            ("https://\u2026", "https://<url>"),
            ("Installing\u2026", "Installing"),
            ("(a button label, menu item, link\u2026)", "(a button label, menu item, link, and similar)"),
            ("1\u20135", "1 to 5"),
            # A cell that is only a spaced en dash is an empty value, written "none".
            (" \u2013 ", "none"),
        )
        for source, expected in cases:
            with self.subTest(source=source):
                self.assertEqual(checker._user_facing(source), expected)


if __name__ == "__main__":
    unittest.main()
