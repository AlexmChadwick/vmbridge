"""Public site content, reproducible builds and Sparkle publishing checks."""

from __future__ import annotations

import importlib.util
import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from parallels_mcp import __version__

ROOT = Path(__file__).resolve().parents[1]
REPO_URL = "https://github.com/AlexmChadwick/vmbridge"


def load_builder():
    path = ROOT / "site" / "build_site.py"
    spec = importlib.util.spec_from_file_location("vmbridge_build_site", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SiteBuildTests(unittest.TestCase):
    def test_public_site_is_free_and_open_source(self) -> None:
        out = ROOT / "site" / "out"
        forbidden = re.compile(
            r"payment|pricing|purchase|checkout|paywall|subscription|trial|activation|licen[cs]e.?key|"
            r"p[o]lar|e[u]la|9[.]99|\bbuy\b",
            re.IGNORECASE,
        )
        for path in out.rglob("*"):
            if path.is_file() and path.suffix != ".png":
                self.assertNotRegex(path.read_text(encoding="utf-8"), forbidden, str(path))
        for path in [*out.rglob("*.html"), out / "llms.txt", out / "llms-full.txt"]:
            text = path.read_text(encoding="utf-8")
            self.assertIn("MIT License", text, str(path))
            self.assertIn(REPO_URL, text, str(path))

    def test_default_origin_is_vmbridge_app_and_can_be_overridden(self) -> None:
        builder = load_builder()
        self.assertEqual(builder.DEFAULT_BASE, "https://vmbridge.app")
        self.assertEqual(builder.ALTERNATE_BASE, "https://vmbridge.pages.dev")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            builder.build(out, "https://vmbridge.pages.dev", "gsc-token-example")
            self.assertFalse((out / "CNAME").exists())
            self.assertTrue((out / ".nojekyll").is_file())
            home = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn('rel="canonical" href="https://vmbridge.pages.dev/"', home)
            self.assertIn("https://vmbridge.pages.dev/assets/icon.png", home)
            missing = (out / "404.html").read_text(encoding="utf-8")
            self.assertIn('rel="canonical" href="https://vmbridge.pages.dev/404.html"', missing)
            self.assertIn("https://vmbridge.pages.dev/assets/og.png", home)
            self.assertIn("summary_large_image", home)
            self.assertIn("Let your AI agent drive Parallels Desktop VMs", home)
            self.assertIn("Free &amp; Open Source (MIT)", home)
            self.assertIn(f'href="{REPO_URL}">View on GitHub</a>', home)
            self.assertIn("Download DMG", home)
            self.assertNotIn("<video", home)
            self.assertIn("prefers-color-scheme", (out / "assets" / "site.css").read_text(encoding="utf-8"))
            self.assertIn("data-theme-toggle", home)
            og = (out / "assets" / "og.png").read_bytes()
            self.assertTrue(og.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(struct.unpack(">II", og[16:24]), (1200, 630))
            self.assertTrue((out / "privacy" / "index.html").is_file())
            self.assertIn(
                "Parallels is a registered trademark of Parallels International GmbH. VMBridge is not affiliated with or endorsed by Parallels.",
                home,
            )
            self.assertTrue((out / "docs" / "quickstart" / "index.md").is_file())
            self.assertIn("gsc-token-example", home)
            self.assertIn(f'href="https://vmbridge.pages.dev/vmbridge-{__version__}.dmg"', home)
            robots = (out / "robots.txt").read_text(encoding="utf-8")
            for bot in ("GPTBot", "ClaudeBot", "PerplexityBot", "Google-Extended"):
                self.assertIn(f"User-agent: {bot}", robots)
                self.assertIn("Allow: /", robots)
            self.assertIn("https://vmbridge.pages.dev/sitemap.xml", robots)
            sitemap = (out / "sitemap.xml").read_text(encoding="utf-8")
            self.assertIn("https://vmbridge.pages.dev/mcp-server-for-parallels-desktop/", sitemap)
            self.assertIn("https://vmbridge.pages.dev/comparison/", sitemap)
            graph = home
            self.assertIn("SoftwareApplication", graph)
            self.assertIn('"isAccessibleForFree": true', graph)
            faq = (out / "faq" / "index.html").read_text(encoding="utf-8")
            self.assertIn("FAQPage", faq)
            self.assertIn("BreadcrumbList", faq)
            self.assertIn("Organization", faq)
            titles = []
            for html_path in out.rglob("*.html"):
                text = html_path.read_text(encoding="utf-8")
                title = text.split("<title>", 1)[1].split("</title>", 1)[0]
                titles.append(title)
                self.assertIn('name="description"', text)
                self.assertIn("rel=\"canonical\"", text)
                self.assertIn("og:title", text)
                self.assertIn("twitter:card", text)
                self.assertIn('alt="VMBridge"', text)
            self.assertEqual(len(titles), len(set(titles)))
            self.assertTrue((out / "llms.txt").is_file())
            self.assertTrue((out / "llms-full.txt").is_file())
            self.assertTrue((out / "docs" / "install" / "index.md").is_file())
            compare = (out / "comparison" / "index.html").read_text(encoding="utf-8")
            self.assertIn("VMBridge", compare)
            appcast = (out / "appcast.xml").read_text(encoding="utf-8")
            self.assertIn("https://vmbridge.pages.dev/appcast.xml", appcast)
            self.assertIn(f"https://vmbridge.pages.dev/vmbridge-{__version__}.dmg", appcast)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            builder.build(out, builder.DEFAULT_BASE, builder.GSC_PLACEHOLDER)
            self.assertEqual((out / "CNAME").read_text(encoding="utf-8"), "vmbridge.app\n")

    def test_checked_in_output_matches_the_default_build(self) -> None:
        builder = load_builder()
        committed = ROOT / "site" / "out"
        self.assertTrue((committed / "index.html").is_file())
        with tempfile.TemporaryDirectory() as tmp:
            fresh = Path(tmp)
            builder.build(fresh, builder.DEFAULT_BASE, builder.GSC_PLACEHOLDER)
            committed_files = sorted(path.relative_to(committed).as_posix() for path in committed.rglob("*") if path.is_file())
            fresh_files = sorted(path.relative_to(fresh).as_posix() for path in fresh.rglob("*") if path.is_file())
            self.assertEqual(committed_files, fresh_files)
            for name in fresh_files:
                self.assertEqual((committed / name).read_bytes(), (fresh / name).read_bytes(), name)


class AppcastTests(unittest.TestCase):
    def test_the_appcast_build_number_matches_the_app(self) -> None:
        builder = load_builder()
        self.assertEqual(builder.build_number("1.0.2"), 10002)
        self.assertEqual(builder.build_number("1.2.10"), 10210)
        for bad in ("1.0", "1.0.2b1", "1.100.0"):
            with self.assertRaises(ValueError):
                builder.build_number(bad)
        expected = f"<sparkle:version>{builder.build_number(__version__)}</sparkle:version>"
        self.assertIn(expected, builder.appcast("https://vmbridge.app", __version__))
        root = Path(__file__).resolve().parents[1]
        self.assertIn(expected, (root / "site" / "out" / "appcast.xml").read_text(encoding="utf-8"))

    def test_a_template_appcast_is_not_publishable(self) -> None:
        builder = load_builder()
        text = builder.appcast("https://vmbridge.app", __version__)
        joined = " ".join(builder.appcast_publish_problems(text, __version__))
        self.assertIn("signature", joined)
        self.assertIn("length", joined)
        self.assertIn("pubDate", joined)

    def test_a_filled_appcast_is_publishable_and_a_stale_build_is_not(self) -> None:
        builder = load_builder()
        text = (
            builder.appcast("https://vmbridge.app", __version__)
            .replace('sparkle:edSignature="ED_SIGNATURE"', 'sparkle:edSignature="c2lnbmF0dXJl"')
            .replace('length="0"', 'length="88710188"')
            .replace("Thu, 01 Jan 2026 00:00:00 +0000", "Fri, 13 Nov 2026 05:00:00 +0000")
        )
        self.assertEqual(builder.appcast_publish_problems(text, __version__), [])
        stale = text.replace(
            f"<sparkle:version>{builder.build_number(__version__)}</sparkle:version>",
            "<sparkle:version>1</sparkle:version>",
        )
        problems = builder.appcast_publish_problems(stale, __version__)
        self.assertTrue(any("sparkle:version is 1" in item for item in problems), problems)

    def test_the_enclosure_must_name_this_versions_dmg(self) -> None:
        builder = load_builder()
        text = (
            builder.appcast("https://vmbridge.app", __version__)
            .replace('sparkle:edSignature="ED_SIGNATURE"', 'sparkle:edSignature="c2lnbmF0dXJl"')
            .replace('length="0"', 'length="88710188"')
            .replace("Thu, 01 Jan 2026 00:00:00 +0000", "Fri, 13 Nov 2026 05:00:00 +0000")
        )
        self.assertEqual(builder.appcast_publish_problems(text, __version__), [])
        wrong = text.replace(f"/vmbridge-{__version__}.dmg", "/vmbridge-1.0.0.dmg")
        problems = builder.appcast_publish_problems(wrong, __version__)
        self.assertTrue(any("enclosure url" in item for item in problems), problems)

    def test_publish_refuses_an_unfilled_appcast(self) -> None:
        root = Path(__file__).resolve().parents[1]
        script = (root / "scripts" / "publish-site.sh").read_text(encoding="utf-8")
        build = script.index('build_site.py" --out')
        check = script.index("--check-appcast")
        push = script.index("push origin")
        self.assertLess(build, check)
        self.assertLess(check, push)
        self.assertIn("exit 1", script[check:push])

    def test_appcast_dmg_length_and_writer(self) -> None:
        builder = load_builder()
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            dmg = folder / "vmbridge.dmg"
            dmg.write_bytes(b"fake-dmg-bytes")
            text = builder.filled_appcast(
                builder.DEFAULT_BASE,
                __version__,
                dmg,
                "c2lnbmF0dXJl",
                "Fri, 13 Nov 2026 05:00:00 +0000",
            )
            self.assertEqual(builder.appcast_publish_problems(text, __version__, dmg), [])
            wrong = text.replace(f'length="{dmg.stat().st_size}"', 'length="1"')
            self.assertTrue(any("expected" in problem for problem in builder.appcast_publish_problems(wrong, __version__, dmg)))

            output = folder / "appcast.xml"
            subprocess.run(
                [sys.executable, str(ROOT / "site/build_site.py"), "--write-appcast", str(output), "--dmg", str(dmg), "--signature", "c2lnbmF0dXJl", "--pubdate", "Fri, 13 Nov 2026 05:00:00 +0000"],
                cwd=ROOT,
                check=True,
            )
            self.assertEqual(builder.appcast_publish_problems(output.read_text(encoding="utf-8"), __version__, dmg), [])

    def test_publish_requires_the_dmg_before_any_push(self) -> None:
        script = (ROOT / "scripts" / "publish-site.sh").read_text(encoding="utf-8")
        requirement = script.index('VMBRIDGE_DMG:-')
        self.assertLess(requirement, script.index("push origin"))
        self.assertIn("exit 1", script[requirement:script.index("push origin")])
        env = os.environ.copy()
        env.pop("VMBRIDGE_DMG", None)
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/publish-site.sh")],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("VMBRIDGE_DMG", result.stderr)


if __name__ == "__main__":
    unittest.main()
