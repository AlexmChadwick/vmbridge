"""The catalog of installable systems: resolving current images, downloading them and creating VMs."""

import asyncio
import atexit
import hashlib
import io
import json
import os
import plistlib
import shutil
import tempfile
import unittest
import urllib.error
from pathlib import Path
from typing import Any
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-systems-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import systems  # noqa: E402
from parallels_mcp.prl import CommandResult, PrlCommandError  # noqa: E402
from parallels_mcp.systems import (  # noqa: E402
    CATALOG,
    USER_AGENT,
    CreateResult,
    ResolvedImage,
    SystemEntry,
    _sha256,
    _sha_from_sums,
    create_vm,
    download,
    images_dir,
    list_systems,
)
from parallels_mcp.vm import VmService  # noqa: E402

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
UUID_NEW = "33333333-3333-3333-3333-333333333333"


# ------------------------------------------------------------------------------------------------ fixtures


def ubuntu_index(*isos: str) -> bytes:
    """An Apache-style directory listing like releases.ubuntu.com's, with the usual companion files."""

    rows = ['<tr><td><a href="SHA256SUMS">SHA256SUMS</a></td><td>2025-02-20</td></tr>']
    for iso in isos:
        for suffix in ("", ".torrent", ".zsync", ".list"):
            rows.append(f'<tr><td><a href="{iso}{suffix}">{iso}{suffix}</a></td><td>2025-02-20 12:00</td><td>5.9G</td></tr>')
    rows.append('<tr><td><a href="ubuntu-24.04.2-live-server-amd64.iso">ubuntu-24.04.2-live-server-amd64.iso</a></td></tr>')
    return ("<html><body><h1>Index of /24.04</h1><table>" + "\n".join(rows) + "</table></body></html>").encode()


def sums(*pairs: tuple[str, str], binary: bool = True) -> bytes:
    return "".join(f"{sha} {'*' if binary else ' '}{name}\n" for sha, name in pairs).encode()


def fedora_rows() -> list[dict[str, Any]]:
    base = "https://download.fedoraproject.org/pub/fedora/linux/releases"

    def row(version: str, arch: str = "x86_64", variant: str = "Workstation", ext: str = "iso", sha: str = SHA_A, size: Any = "2288939008") -> dict:
        return {
            "version": version, "arch": arch, "variant": variant, "subvariant": variant, "sha256": sha, "size": size,
            "link": f"{base}/{version}/{variant}/{arch}/iso/Fedora-{variant}-Live-{arch}-{version}-1.4.{ext}",
        }

    return [
        row("40", sha=SHA_A), row("41", sha=SHA_B), row("41", "aarch64", sha=SHA_C, size="2200000000"),
        row("42 Beta", sha="d" * 64), row("43", variant="Server"), row("43", ext="raw.xz"), row("39", sha="e" * 64),
        row("42", "x86_64", sha="f" * 64, size=None),
    ]


def mesu_plist(*versions: tuple[str, str], extra: dict | None = None) -> bytes:
    builds: dict[str, Any] = {}
    for number, (version, url) in enumerate(versions):
        builds[f"BUILD{number}"] = {"Restore": {"FirmwareURL": url, "ProductVersion": version, "BuildVersion": f"BUILD{number}"}}
    builds.update(extra or {})
    return plistlib.dumps({"MobileDeviceSoftwareVersionsByVersion": {"1": {"MobileDeviceSoftwareVersions": {"VirtualMac2,1": builds}}}})


MESU_URL = "https://mesu.apple.com/assets/macos/com_apple_macOSIPSW/com_apple_macOSIPSW.xml"


class FakeNetwork:
    """Replaces ``systems._fetch``: serves canned bodies by URL and records what was asked for."""

    def __init__(self, pages: dict[str, bytes | Exception] | None = None) -> None:
        self.pages = dict(pages or {})
        self.requests: list[str] = []

    async def __call__(self, url: str, timeout: float = 30.0) -> bytes:
        self.requests.append(url)
        page = self.pages.get(url)
        if page is None:
            raise OSError(f"HTTP Error 404: Not Found ({url})")
        if isinstance(page, Exception):
            raise page
        return page


class SystemsTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="pmcp-test-systems-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = mock.patch.dict(
            os.environ,
            {"PARALLELS_MCP_HOME": str(self.home / "state"), "PARALLELS_MCP_IMAGES": str(self.home / "images"), "PARALLELS_MCP_NO_ELICIT": "1"},
        )
        env.start()
        self.addCleanup(env.stop)
        self.net = FakeNetwork()
        patcher = mock.patch("parallels_mcp.systems._fetch", new=self.net)
        patcher.start()
        self.addCleanup(patcher.stop)

        async def no_size(url: str, timeout: float = 20.0) -> None:
            return None

        sizes = mock.patch("parallels_mcp.systems._content_length", new=no_size)
        sizes.start()
        self.addCleanup(sizes.stop)

    def arch(self, arm: bool) -> None:
        patcher = mock.patch("parallels_mcp.systems._arm", return_value=arm)
        patcher.start()
        self.addCleanup(patcher.stop)


# ================================================================================================
# Small helpers
# ================================================================================================


class ImagesDirTests(SystemsTestCase):
    def test_the_images_folder_follows_the_environment_and_is_created(self) -> None:
        path = images_dir()
        self.assertEqual(path, self.home / "images")
        self.assertTrue(path.is_dir())

    def test_the_default_is_a_folder_in_downloads(self) -> None:
        env = {k: v for k, v in os.environ.items() if k not in {"PARALLELS_MCP_IMAGES", "VMBRIDGE_IMAGES"}}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(Path, "home", return_value=self.home / "fakehome"):
            self.assertEqual(images_dir(), self.home / "fakehome" / "Downloads" / "VMBridge Images")
            self.assertTrue(images_dir().is_dir())

    def test_a_tilde_in_the_override_is_expanded(self) -> None:
        with mock.patch.dict(os.environ, {"PARALLELS_MCP_IMAGES": "~/pmcp-images-test"}), mock.patch.object(Path, "home", return_value=self.home):
            with mock.patch.object(Path, "expanduser", lambda self_: self.home / str(self_).lstrip("~/")):
                self.assertEqual(images_dir(), self.home / "pmcp-images-test")


class ArchTests(unittest.TestCase):
    def test_apple_silicon_names(self) -> None:
        for machine, expected in (("arm64", True), ("aarch64", True), ("ARM64", True), ("x86_64", False), ("AMD64", False), ("i386", False)):
            with self.subTest(machine=machine):
                with mock.patch("parallels_mcp.systems.platform.machine", return_value=machine):
                    self.assertEqual(systems._arm(), expected)


class Sha256Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="pmcp-test-sha-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def test_known_digests(self) -> None:
        for data, digest in (
            (b"abc", "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"),
            (b"", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"),
        ):
            path = self.dir / "f"
            path.write_bytes(data)
            with self.subTest(size=len(data)):
                self.assertEqual(_sha256(path), digest)

    def test_files_larger_than_the_read_block_are_hashed_whole(self) -> None:
        data = os.urandom((1 << 22) + 12345)
        path = self.dir / "big"
        path.write_bytes(data)
        self.assertEqual(_sha256(path), hashlib.sha256(data).hexdigest())


class FetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_sends_a_user_agent_and_returns_the_body(self) -> None:
        seen: dict[str, Any] = {}

        class Response:
            def __enter__(self) -> "Response":
                return self

            def __exit__(self, *exc: Any) -> None:
                return None

            def read(self) -> bytes:
                return b"body"

        def fake_urlopen(request: Any, timeout: float | None = None) -> Response:
            seen["url"], seen["headers"], seen["timeout"] = request.full_url, dict(request.header_items()), timeout
            return Response()

        with mock.patch("parallels_mcp.systems.urllib.request.urlopen", new=fake_urlopen):
            body = await systems._fetch("https://example.invalid/index", timeout=7.0)
        self.assertEqual(body, b"body")
        self.assertEqual(seen["url"], "https://example.invalid/index")
        self.assertEqual(seen["headers"]["User-agent"], USER_AGENT)
        self.assertEqual(seen["timeout"], 7.0)

    async def test_fetch_errors_propagate(self) -> None:
        with mock.patch("parallels_mcp.systems.urllib.request.urlopen", side_effect=OSError("network down")):
            with self.assertRaisesRegex(OSError, "network down"):
                await systems._fetch("https://example.invalid/")


class ShaFromSumsTests(SystemsTestCase):
    async def lookup(self, body: bytes | Exception | None, filename: str = "ubuntu-24.04.2-desktop-amd64.iso") -> str | None:
        if body is not None:
            self.net.pages["https://x/SHA256SUMS"] = body
        return await _sha_from_sums("https://x/SHA256SUMS", filename)

    async def test_the_binary_marker_format(self) -> None:
        body = sums((SHA_A, "other.iso"), (SHA_B, "ubuntu-24.04.2-desktop-amd64.iso"))
        self.assertEqual(await self.lookup(body), SHA_B)

    async def test_the_text_mode_format_with_two_spaces(self) -> None:
        body = sums((SHA_A, "ubuntu-24.04.2-desktop-amd64.iso"), binary=False)
        self.assertEqual(await self.lookup(body), SHA_A)

    async def test_windows_line_endings_and_blank_lines(self) -> None:
        body = f"\r\n{SHA_C} *ubuntu-24.04.2-desktop-amd64.iso\r\n\r\n".encode()
        self.assertEqual(await self.lookup(body), SHA_C)

    async def test_the_file_name_must_match_exactly(self) -> None:
        body = sums((SHA_A, "ubuntu-24.04.2-desktop-amd64.iso.zsync"), (SHA_B, "xubuntu-24.04.2-desktop-amd64.iso"))
        self.assertIsNone(await self.lookup(body))

    async def test_only_lowercase_sha256_digests_are_accepted(self) -> None:
        for bad in (SHA_A.upper(), "a" * 63, "a" * 65, "g" * 64, "md5:" + "a" * 32):
            with self.subTest(digest=bad[:10]):
                self.assertIsNone(await self.lookup(f"{bad}  ubuntu-24.04.2-desktop-amd64.iso\n".encode()))

    async def test_a_missing_or_unreachable_list_means_no_checksum(self) -> None:
        self.assertIsNone(await _sha_from_sums("https://x/missing", "f.iso"))
        self.assertIsNone(await self.lookup(OSError("timed out")))

    async def test_garbage_is_ignored(self) -> None:
        self.assertIsNone(await self.lookup(b"\xff\xfe not a checksum file \x00"))
        self.assertIsNone(await self.lookup(b""))

    async def test_the_first_matching_line_wins(self) -> None:
        body = sums((SHA_A, "ubuntu-24.04.2-desktop-amd64.iso"), (SHA_B, "ubuntu-24.04.2-desktop-amd64.iso"))
        self.assertEqual(await self.lookup(body), SHA_A)


# ================================================================================================
# Resolvers
# ================================================================================================


class UbuntuResolverTests(SystemsTestCase):
    async def test_the_amd64_desktop_image_is_found_with_its_checksum(self) -> None:
        self.arch(False)
        base = "https://releases.ubuntu.com/24.04/"
        self.net.pages[base] = ubuntu_index("ubuntu-24.04.2-desktop-amd64.iso", "ubuntu-24.04.2-desktop-arm64.iso")
        self.net.pages[base + "SHA256SUMS"] = sums((SHA_A, "ubuntu-24.04.2-desktop-amd64.iso"), (SHA_B, "ubuntu-24.04.2-desktop-arm64.iso"))
        image = await CATALOG["ubuntu-24.04"].resolver()
        self.assertEqual(
            (image.system, image.name, image.url, image.filename, image.kind, image.distribution, image.sha256),
            ("ubuntu-24.04", "Ubuntu 24.04.2 LTS Desktop", base + "ubuntu-24.04.2-desktop-amd64.iso", "ubuntu-24.04.2-desktop-amd64.iso",
             "iso", "ubuntu", SHA_A),
        )
        self.assertEqual(self.net.requests, [base, base + "SHA256SUMS"])

    async def test_apple_silicon_uses_the_arm64_directory_and_image(self) -> None:
        self.arch(True)
        base = "https://cdimage.ubuntu.com/releases/24.04/release/"
        self.net.pages[base] = ubuntu_index("ubuntu-24.04.2-desktop-arm64.iso")
        self.net.pages[base + "SHA256SUMS"] = sums((SHA_B, "ubuntu-24.04.2-desktop-arm64.iso"))
        image = await CATALOG["ubuntu-24.04"].resolver()
        self.assertEqual((image.url, image.sha256), (base + "ubuntu-24.04.2-desktop-arm64.iso", SHA_B))

    async def test_the_newest_point_release_wins_numerically(self) -> None:
        self.arch(False)
        base = "https://releases.ubuntu.com/24.04/"
        self.net.pages[base] = ubuntu_index("ubuntu-24.04.9-desktop-amd64.iso", "ubuntu-24.04.10-desktop-amd64.iso", "ubuntu-24.04.1-desktop-amd64.iso")
        image = await CATALOG["ubuntu-24.04"].resolver()
        self.assertEqual(image.filename, "ubuntu-24.04.10-desktop-amd64.iso")
        self.assertEqual(image.name, "Ubuntu 24.04.10 LTS Desktop")

    async def test_a_point_release_beats_the_original_release_image_listed_beside_it(self) -> None:
        # Fixed: the version key used to include the architecture's "64", so the base 24.04 image outranked 24.04.2.
        self.arch(False)
        base = "https://releases.ubuntu.com/24.04/"
        self.net.pages[base] = ubuntu_index("ubuntu-24.04-desktop-amd64.iso", "ubuntu-24.04.2-desktop-amd64.iso")
        image = await CATALOG["ubuntu-24.04"].resolver()
        self.assertEqual(image.filename, "ubuntu-24.04.2-desktop-amd64.iso")

    async def test_other_editions_and_architectures_are_ignored(self) -> None:
        self.arch(False)
        base = "https://releases.ubuntu.com/24.04/"
        self.net.pages[base] = ubuntu_index("ubuntu-24.04.2-desktop-arm64.iso")  # only the wrong architecture (plus a live-server)
        with self.assertRaisesRegex(RuntimeError, "No Ubuntu 24.04 desktop image found at https://releases.ubuntu.com/24.04/"):
            await CATALOG["ubuntu-24.04"].resolver()

    async def test_a_listing_with_no_images_is_an_error(self) -> None:
        self.arch(False)
        self.net.pages["https://releases.ubuntu.com/26.04/"] = b"<html>nothing here</html>"
        with self.assertRaisesRegex(RuntimeError, "No Ubuntu 26.04 desktop image found"):
            await CATALOG["ubuntu-26.04"].resolver()

    async def test_a_missing_checksum_list_only_loses_the_checksum(self) -> None:
        self.arch(False)
        base = "https://releases.ubuntu.com/24.04/"
        self.net.pages[base] = ubuntu_index("ubuntu-24.04.2-desktop-amd64.iso")
        image = await CATALOG["ubuntu-24.04"].resolver()
        self.assertIsNone(image.sha256)

    async def test_an_unreachable_index_raises(self) -> None:
        self.arch(False)
        with self.assertRaises(OSError):
            await CATALOG["ubuntu-24.04"].resolver()

    async def test_the_two_lts_releases_resolve_to_their_own_directories(self) -> None:
        self.arch(False)
        self.net.pages["https://releases.ubuntu.com/26.04/"] = ubuntu_index("ubuntu-26.04-desktop-amd64.iso")
        image = await CATALOG["ubuntu-26.04"].resolver()
        self.assertEqual((image.system, image.filename, image.name), ("ubuntu-26.04", "ubuntu-26.04-desktop-amd64.iso", "Ubuntu 26.04 LTS Desktop"))


class FedoraResolverTests(SystemsTestCase):
    URL = "https://fedoraproject.org/releases.json"

    async def resolve(self, rows: Any, arm: bool = False) -> ResolvedImage:
        self.arch(arm)
        self.net.pages[self.URL] = json.dumps(rows).encode()
        return await CATALOG["fedora"].resolver()

    async def test_the_newest_numeric_workstation_iso_for_this_mac_wins(self) -> None:
        image = await self.resolve(fedora_rows())
        self.assertEqual(image.system, "fedora")
        self.assertEqual(image.name, "Fedora Workstation 42")
        self.assertEqual(image.filename, "Fedora-Workstation-Live-x86_64-42-1.4.iso")
        self.assertTrue(image.url.endswith("/42/Workstation/x86_64/iso/Fedora-Workstation-Live-x86_64-42-1.4.iso"))
        self.assertEqual((image.kind, image.distribution, image.sha256), ("iso", "fedora", "f" * 64))
        self.assertIsNone(image.size, "an unparsable size is dropped")

    async def test_apple_silicon_gets_the_aarch64_build(self) -> None:
        image = await self.resolve(fedora_rows(), arm=True)
        self.assertEqual(image.name, "Fedora Workstation 41")
        self.assertIn("aarch64", image.filename)
        self.assertEqual((image.sha256, image.size), (SHA_C, 2200000000))

    async def test_versions_compare_as_numbers(self) -> None:
        rows = [row for row in fedora_rows() if row["version"] in {"9", "40"}]
        rows += [{**fedora_rows()[0], "version": "9"}, {**fedora_rows()[0], "version": "100", "link": fedora_rows()[0]["link"].replace("40", "100")}]
        image = await self.resolve(rows)
        self.assertEqual(image.name, "Fedora Workstation 100")

    async def test_betas_servers_and_non_iso_links_are_ignored(self) -> None:
        rows = [r for r in fedora_rows() if r["version"] in {"42 Beta", "43"}]
        with self.assertRaisesRegex(RuntimeError, "lists no Workstation image for this Mac"):
            await self.resolve(rows)

    async def test_no_matching_architecture_is_an_error(self) -> None:
        rows = [r for r in fedora_rows() if r["arch"] == "x86_64"]
        with self.assertRaisesRegex(RuntimeError, "no Workstation image for this Mac"):
            await self.resolve(rows, arm=True)

    async def test_an_empty_index_is_an_error(self) -> None:
        with self.assertRaises(RuntimeError):
            await self.resolve([])

    async def test_sizes_are_parsed_only_when_they_are_digits(self) -> None:
        for size, expected in (("2288939008", 2288939008), (2288939008, 2288939008), ("", None), (None, None), ("2.2 GB", None)):
            with self.subTest(size=size):
                rows = [{**fedora_rows()[1], "size": size}]
                image = await self.resolve(rows)
                self.assertEqual(image.size, expected)

    async def test_a_missing_sha256_is_none(self) -> None:
        row = {k: v for k, v in fedora_rows()[1].items() if k != "sha256"}
        self.assertIsNone((await self.resolve([row])).sha256)

    async def test_invalid_json_raises(self) -> None:
        self.arch(False)
        self.net.pages[self.URL] = b"<html>rate limited</html>"
        with self.assertRaises(ValueError):
            await CATALOG["fedora"].resolver()


class DebianResolverTests(SystemsTestCase):
    def index(self, *names: str) -> bytes:
        links = "".join(f'<a href="{n}">{n}</a>\n<a href="{n}.torrent">x</a>' for n in names)
        return f"<html><body><pre>{links}<a href='SHA256SUMS'>SHA256SUMS</a></pre></body></html>".encode()

    async def test_the_netinst_image_for_this_arch_is_found_with_its_checksum(self) -> None:
        self.arch(False)
        base = "https://cdimage.debian.org/debian-cd/current/amd64/iso-cd/"
        self.net.pages[base] = self.index("debian-12.10.0-amd64-netinst.iso", "debian-edu-12.10.0-amd64-netinst.iso", "debian-12.10.0-amd64-xfce-CD-1.iso")
        self.net.pages[base + "SHA256SUMS"] = sums((SHA_A, "debian-12.10.0-amd64-netinst.iso"))
        image = await CATALOG["debian"].resolver()
        self.assertEqual(
            (image.system, image.name, image.url, image.filename, image.kind, image.distribution, image.sha256),
            ("debian", "Debian (netinst)", base + "debian-12.10.0-amd64-netinst.iso", "debian-12.10.0-amd64-netinst.iso", "iso", "debian", SHA_A),
        )
        self.assertIn("internet", image.notes)

    async def test_apple_silicon_uses_the_arm64_directory(self) -> None:
        self.arch(True)
        base = "https://cdimage.debian.org/debian-cd/current/arm64/iso-cd/"
        self.net.pages[base] = self.index("debian-12.10.0-arm64-netinst.iso")
        image = await CATALOG["debian"].resolver()
        self.assertEqual(image.url, base + "debian-12.10.0-arm64-netinst.iso")

    async def test_no_netinst_image_is_an_error(self) -> None:
        self.arch(False)
        self.net.pages["https://cdimage.debian.org/debian-cd/current/amd64/iso-cd/"] = self.index("debian-12.10.0-amd64-xfce-CD-1.iso")
        with self.assertRaisesRegex(RuntimeError, "No Debian netinst image found"):
            await CATALOG["debian"].resolver()

    async def test_a_newer_point_release_with_more_digits_wins(self) -> None:
        # Fixed: candidates used to be sorted as text, so "12.9.0" outranked "12.10.0" (Kali had the same problem).
        self.arch(False)
        self.net.pages["https://cdimage.debian.org/debian-cd/current/amd64/iso-cd/"] = self.index(
            "debian-12.9.0-amd64-netinst.iso", "debian-12.10.0-amd64-netinst.iso"
        )
        image = await CATALOG["debian"].resolver()
        self.assertEqual(image.filename, "debian-12.10.0-amd64-netinst.iso")


class NewestTests(unittest.TestCase):
    def newest(self, names: list[str], prefix: str) -> str:
        return systems._newest(names, prefix)

    def test_version_parts_compare_as_numbers(self) -> None:
        self.assertEqual(self.newest(["debian-12.9.0-amd64-netinst.iso", "debian-12.10.0-amd64-netinst.iso"], "debian-"), "debian-12.10.0-amd64-netinst.iso")
        self.assertEqual(self.newest(["kali-linux-2025.9-installer-amd64.iso", "kali-linux-2025.10-installer-amd64.iso"], "kali-linux-"),
                         "kali-linux-2025.10-installer-amd64.iso")

    def test_a_point_release_beats_its_base_release(self) -> None:
        names = ["ubuntu-24.04-desktop-amd64.iso", "ubuntu-24.04.2-desktop-amd64.iso", "ubuntu-24.04.1-desktop-amd64.iso"]
        self.assertEqual(self.newest(names, "ubuntu-"), "ubuntu-24.04.2-desktop-amd64.iso")

    def test_a_letter_suffix_beats_the_plain_release(self) -> None:
        names = ["kali-linux-2025.1-installer-amd64.iso", "kali-linux-2025.1c-installer-amd64.iso", "kali-linux-2024.4-installer-amd64.iso"]
        self.assertEqual(self.newest(names, "kali-linux-"), "kali-linux-2025.1c-installer-amd64.iso")

    def test_the_letter_suffixes_order_alphabetically(self) -> None:
        names = ["kali-linux-2025.1a-installer-amd64.iso", "kali-linux-2025.1c-installer-amd64.iso", "kali-linux-2025.1b-installer-amd64.iso"]
        self.assertEqual(self.newest(names, "kali-linux-"), "kali-linux-2025.1c-installer-amd64.iso")

    def test_numbers_elsewhere_in_the_name_never_count(self) -> None:
        """Only the version right after the prefix matters, not the architecture's 64 or a later number."""

        names = ["debian-12.2.0-amd64-netinst.iso", "debian-12.10.0-arm64-netinst.iso"]
        self.assertEqual(self.newest(names, "debian-"), "debian-12.10.0-arm64-netinst.iso")
        self.assertEqual(self.newest(["ubuntu-24.04.2-desktop-amd64.iso", "ubuntu-24.04.10-desktop-amd64.iso"], "ubuntu-"), "ubuntu-24.04.10-desktop-amd64.iso")

    def test_the_answer_does_not_depend_on_the_order_of_the_list(self) -> None:
        import itertools

        names = ["debian-12.9.0-amd64-netinst.iso", "debian-12.10.0-amd64-netinst.iso", "debian-11.11.0-amd64-netinst.iso", "debian-12.1.0-amd64-netinst.iso"]
        for permutation in itertools.permutations(names):
            self.assertEqual(self.newest(list(permutation), "debian-"), "debian-12.10.0-amd64-netinst.iso")

    def test_a_single_name_is_returned(self) -> None:
        self.assertEqual(self.newest(["ubuntu-26.04-desktop-amd64.iso"], "ubuntu-"), "ubuntu-26.04-desktop-amd64.iso")

    def test_names_that_do_not_look_like_versions_rank_last(self) -> None:
        self.assertEqual(self.newest(["ubuntu-weird.iso", "ubuntu-1.0-desktop-amd64.iso"], "ubuntu-"), "ubuntu-1.0-desktop-amd64.iso")

    def test_no_names_is_an_error(self) -> None:
        with self.assertRaises(ValueError):
            self.newest([], "ubuntu-")


class KaliResolverTests(SystemsTestCase):
    async def test_the_newest_installer_wins_when_several_are_listed(self) -> None:
        self.arch(False)
        base = "https://cdimage.kali.org/current/"
        self.net.pages[base] = "".join(
            f'<a href="{n}">{n}</a>' for n in (
                "kali-linux-2024.4-installer-amd64.iso", "kali-linux-2025.1-installer-amd64.iso", "kali-linux-2025.1c-installer-amd64.iso",
                "kali-linux-2025.10-installer-amd64.iso", "kali-linux-2025.9-installer-amd64.iso",
            )
        ).encode()
        image = await CATALOG["kali"].resolver()
        self.assertEqual(image.filename, "kali-linux-2025.10-installer-amd64.iso")

    async def test_the_installer_for_this_arch_is_found(self) -> None:
        self.arch(False)
        base = "https://cdimage.kali.org/current/"
        listing = "".join(
            f'<a href="{n}">{n}</a>' for n in (
                "kali-linux-2025.1c-installer-amd64.iso", "kali-linux-2025.1c-installer-netinst-amd64.iso",
                "kali-linux-2025.1c-installer-purple-amd64.iso", "kali-linux-2025.1c-live-amd64.iso", "kali-linux-2025.1c-installer-arm64.iso",
            )
        )
        self.net.pages[base] = listing.encode()
        self.net.pages[base + "SHA256SUMS"] = sums((SHA_C, "kali-linux-2025.1c-installer-amd64.iso"))
        image = await CATALOG["kali"].resolver()
        self.assertEqual(
            (image.system, image.name, image.url, image.kind, image.distribution, image.sha256),
            ("kali", "Kali Linux", base + "kali-linux-2025.1c-installer-amd64.iso", "iso", "kali", SHA_C),
        )

    async def test_apple_silicon_gets_the_arm64_installer(self) -> None:
        self.arch(True)
        self.net.pages["https://cdimage.kali.org/current/"] = b'<a href="kali-linux-2025.1c-installer-arm64.iso">x</a><a href="kali-linux-2025.1c-installer-amd64.iso">y</a>'
        self.assertEqual((await CATALOG["kali"].resolver()).filename, "kali-linux-2025.1c-installer-arm64.iso")

    async def test_no_installer_is_an_error(self) -> None:
        self.arch(False)
        self.net.pages["https://cdimage.kali.org/current/"] = b'<a href="kali-linux-2025.1c-live-amd64.iso">live only</a>'
        with self.assertRaisesRegex(RuntimeError, "No Kali installer image found"):
            await CATALOG["kali"].resolver()


class MacosResolverTests(SystemsTestCase):
    IPSW = "https://updates.cdn-apple.com/2025/macos/{v}/UniversalMac_{v}_Restore.ipsw"

    def catalog(self, *versions: str, extra: dict | None = None) -> None:
        self.net.pages[MESU_URL] = mesu_plist(*((v, self.IPSW.format(v=v)) for v in versions), extra=extra)

    async def resolve(self, host: str = "15.6") -> ResolvedImage:
        self.arch(True)
        with mock.patch("parallels_mcp.systems.platform.mac_ver", return_value=(host, ("", "", ""), "")):
            return await CATALOG["macos"].resolver()

    async def test_the_newest_restore_image_in_apples_catalog_is_chosen(self) -> None:
        self.catalog("14.7.1", "15.0", "15.6")
        image = await self.resolve("26.0")
        self.assertEqual(
            (image.system, image.name, image.kind, image.distribution, image.filename),
            ("macos", "macOS 15.6", "ipsw", "macos", "UniversalMac_15.6_Restore.ipsw"),
        )
        self.assertEqual(image.url, self.IPSW.format(v="15.6"))
        self.assertIsNone(image.sha256)
        self.assertIn("Setup Assistant", image.notes)
        self.assertNotIn("18 GB", image.notes)

    async def test_versions_compare_as_numbers_not_text(self) -> None:
        self.catalog("15.9", "15.10", "15.2")
        self.assertEqual((await self.resolve("26.0")).name, "macOS 15.10")

    async def test_a_newer_macos_than_the_host_comes_with_a_warning(self) -> None:
        self.catalog("26.0")
        image = await self.resolve("15.6")
        self.assertIn("macOS 26.0 is newer than this Mac's macOS", image.notes)
        self.assertIn("at least as new", image.notes)

    async def test_no_warning_when_the_host_is_at_least_as_new(self) -> None:
        self.catalog("15.6")
        for host in ("15.6", "15.7", "26.0"):
            with self.subTest(host=host):
                self.assertNotIn("newer", (await self.resolve(host)).notes)

    async def test_an_unreadable_host_version_gives_no_warning(self) -> None:
        self.catalog("26.0")
        self.assertNotIn("newer", (await self.resolve("")).notes)

    async def test_entries_without_a_restore_image_are_skipped(self) -> None:
        self.catalog("15.0", extra={
            "NOIMAGE": {"Update": {"FirmwareURL": "https://x/y.ipsw"}},
            "NOTIPSW": {"Restore": {"FirmwareURL": "https://x/y.dmg", "ProductVersion": "99.0"}},
            "ODD": "a string where a dict is expected",
        })
        self.assertEqual((await self.resolve("26.0")).name, "macOS 15.0")

    async def test_an_empty_catalog_is_an_error(self) -> None:
        self.net.pages[MESU_URL] = mesu_plist()
        self.arch(True)
        with self.assertRaisesRegex(RuntimeError, "listed no macOS images"):
            await CATALOG["macos"].resolver()

    async def test_intel_macs_cannot_use_restore_images_and_no_request_is_made(self) -> None:
        self.arch(False)
        with self.assertRaisesRegex(RuntimeError, "need an Apple silicon Mac"):
            await CATALOG["macos"].resolver()
        self.assertEqual(self.net.requests, [])

    async def test_a_broken_catalog_raises(self) -> None:
        self.arch(True)
        self.net.pages[MESU_URL] = b"<html>not a plist</html>"
        with self.assertRaises(Exception):
            await CATALOG["macos"].resolver()


# ================================================================================================
# The catalog and listing
# ================================================================================================


class CatalogTests(unittest.TestCase):
    def test_the_catalog_lists_the_documented_systems(self) -> None:
        self.assertEqual(list(CATALOG), ["ubuntu-24.04", "ubuntu-26.04", "fedora", "debian", "kali", "macos"])

    def test_every_entry_is_complete_and_consistent(self) -> None:
        for key, entry in CATALOG.items():
            with self.subTest(system=key):
                self.assertIsInstance(entry, SystemEntry)
                self.assertEqual(entry.id, key)
                self.assertTrue(entry.name and entry.family in {"linux", "macos"})
                self.assertIn(entry.kind, {"iso", "ipsw"})
                self.assertTrue(callable(entry.resolver))
                self.assertGreaterEqual(entry.defaults["cpus"], 2)
                self.assertGreaterEqual(entry.defaults["memory_mb"], 2048)

    def test_isos_come_with_a_disk_size_and_macos_does_not(self) -> None:
        for key, entry in CATALOG.items():
            with self.subTest(system=key):
                if entry.kind == "iso":
                    self.assertGreaterEqual(entry.defaults["disk_gb"], 32)
                else:
                    self.assertNotIn("disk_gb", entry.defaults)

    def test_windows_11_is_deliberately_not_in_the_catalog(self) -> None:
        self.assertNotIn("windows-11", CATALOG)
        self.assertEqual({e.family for e in CATALOG.values()}, {"linux", "macos"})

    def test_resolved_image_defaults(self) -> None:
        image = ResolvedImage("s", "n", "u", "f", "iso", "linux")
        self.assertEqual((image.sha256, image.size, image.notes), (None, None, ""))


class ListSystemsTests(SystemsTestCase):
    async def test_without_resolving_it_lists_what_is_known_offline(self) -> None:
        rows = await list_systems()
        self.assertEqual(self.net.requests, [], "listing the menu must not touch the network")
        self.assertEqual([row["id"] for row in rows], [*CATALOG, "windows-11"])
        ubuntu = rows[0]
        self.assertEqual(ubuntu, {"id": "ubuntu-24.04", "name": "Ubuntu 24.04 LTS Desktop", "family": "linux", "kind": "iso",
                                  "defaults": {"cpus": 4, "memory_mb": 4096, "disk_gb": 64}})
        self.assertNotIn("version", ubuntu)

    async def test_windows_is_listed_as_unavailable_with_the_alternative(self) -> None:
        windows = (await list_systems())[-1]
        self.assertEqual((windows["id"], windows["family"], windows["kind"], windows["available"]), ("windows-11", "windows", "iso", False))
        self.assertIn("image_path", windows["notes"])

    async def test_resolving_adds_the_current_version_url_and_download_state(self) -> None:
        self.arch(False)
        self.net.pages["https://releases.ubuntu.com/24.04/"] = ubuntu_index("ubuntu-24.04.2-desktop-amd64.iso")
        self.net.pages["https://releases.ubuntu.com/26.04/"] = ubuntu_index("ubuntu-26.04-desktop-amd64.iso")
        self.net.pages["https://fedoraproject.org/releases.json"] = json.dumps(fedora_rows()).encode()
        (images_dir() / "ubuntu-24.04.2-desktop-amd64.iso").write_bytes(b"cached")
        rows = {row["id"]: row for row in await list_systems(resolve=True)}
        ubuntu = rows["ubuntu-24.04"]
        self.assertEqual(ubuntu["version"], "Ubuntu 24.04.2 LTS Desktop")
        self.assertEqual(ubuntu["url"], "https://releases.ubuntu.com/24.04/ubuntu-24.04.2-desktop-amd64.iso")
        self.assertIs(ubuntu["downloaded"], True)
        self.assertIs(rows["ubuntu-26.04"]["downloaded"], False)
        self.assertEqual(rows["fedora"]["size"], None)
        self.assertEqual(rows["fedora"]["version"], "Fedora Workstation 42")

    async def test_a_system_that_cannot_be_resolved_reports_why_without_breaking_the_list(self) -> None:
        self.arch(False)
        rows = {row["id"]: row for row in await list_systems(resolve=True)}
        self.assertEqual(len(rows), len(CATALOG) + 1)
        for key in CATALOG:
            self.assertIn("error", rows[key], key)
            self.assertNotIn("version", rows[key])
        self.assertIn("need an Apple silicon Mac", rows["macos"]["error"])
        self.assertIn("windows-11", rows)


# ================================================================================================
# Downloading
# ================================================================================================


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200, length: str | None = "auto", chunk: int = 1 << 20) -> None:
        self.status = status
        self._buffer = io.BytesIO(body)
        self.headers = {} if length is None else {"Content-Length": str(len(body)) if length == "auto" else length}
        self.reads: list[int] = []

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def read(self, n: int = -1) -> bytes:
        self.reads.append(n)
        return self._buffer.read(n)


class DownloadTests(SystemsTestCase):
    def serve(self, *responses: FakeResponse):
        """Patch urlopen to hand out these responses in order, remembering the requests."""

        queue = list(responses)
        seen: list[Any] = []

        def fake_urlopen(request: Any, timeout: float | None = None) -> FakeResponse:
            seen.append((request.full_url, dict(request.header_items()), timeout))
            return queue.pop(0)

        patcher = mock.patch("parallels_mcp.systems.urllib.request.urlopen", new=fake_urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def image(self, body: bytes, **kwargs: Any) -> ResolvedImage:
        defaults = dict(system="x", name="X 1.0", url="https://example.invalid/x-1.0.iso", filename="x-1.0.iso", kind="iso", distribution="linux")
        defaults.update(kwargs)
        return ResolvedImage(**defaults)

    async def test_a_download_is_saved_under_its_file_name(self) -> None:
        body = os.urandom(5000)
        seen = self.serve(FakeResponse(body))
        path = await download(self.image(body))
        self.assertEqual(path, images_dir() / "x-1.0.iso")
        self.assertEqual(path.read_bytes(), body)
        self.assertEqual(list(images_dir().glob("*.part")), [], "the partial file is renamed, not left behind")
        (url, headers, timeout), = seen
        self.assertEqual(url, "https://example.invalid/x-1.0.iso")
        self.assertEqual(headers["User-agent"], USER_AGENT)
        self.assertNotIn("Range", headers)
        self.assertEqual(timeout, 60)

    async def test_a_matching_checksum_is_verified_and_accepted(self) -> None:
        body = b"installer bytes" * 1000
        self.serve(FakeResponse(body))
        path = await download(self.image(body, sha256=hashlib.sha256(body).hexdigest()))
        self.assertEqual(path.read_bytes(), body)

    async def test_a_checksum_mismatch_discards_the_download(self) -> None:
        body = b"tampered" * 100
        self.serve(FakeResponse(body))
        with self.assertRaisesRegex(RuntimeError, "Checksum mismatch for x-1.0.iso; the download was discarded"):
            await download(self.image(body, sha256=SHA_A))
        self.assertEqual(list(images_dir().iterdir()), [], "neither the partial nor the final file remains")

    async def test_progress_is_reported_and_the_checksum_step_is_announced(self) -> None:
        body = os.urandom(3 * (1 << 20) + 17)
        self.serve(FakeResponse(body))
        events: list[tuple[float, float | None, str]] = []

        async def progress(done: float, total: float | None, message: str) -> None:
            events.append((done, total, message))

        await download(self.image(body, sha256=hashlib.sha256(body).hexdigest()), progress)
        await asyncio.sleep(0.05)  # progress posted from the download thread runs on the loop
        self.assertTrue(any(m.startswith("Downloading x-1.0.iso:") and total == len(body) for _, total, m in events), events)
        self.assertIn((0, None, "Verifying checksum"), events)

    async def test_an_existing_complete_file_is_not_downloaded_again(self) -> None:
        body = b"already here"
        (images_dir() / "x-1.0.iso").write_bytes(body)
        seen = self.serve()
        path = await download(self.image(body, size=len(body)))
        self.assertEqual(path.read_bytes(), body)
        self.assertEqual(seen, [], "no request at all")

    async def test_an_existing_file_of_unknown_expected_size_is_trusted(self) -> None:
        (images_dir() / "x-1.0.iso").write_bytes(b"whatever")
        seen = self.serve()
        await download(self.image(b"", size=None))
        self.assertEqual(seen, [])

    async def test_an_existing_file_of_the_wrong_size_is_fetched_again(self) -> None:
        body = b"the real thing" * 50
        (images_dir() / "x-1.0.iso").write_bytes(b"truncated")
        self.serve(FakeResponse(body))
        path = await download(self.image(body, size=len(body)))
        self.assertEqual(path.read_bytes(), body)

    async def test_a_partial_download_is_resumed_with_a_range_request(self) -> None:
        body = os.urandom(10_000)
        (images_dir() / "x-1.0.iso.part").write_bytes(body[:4000])
        seen = self.serve(FakeResponse(body[4000:], status=206))
        path = await download(self.image(body, sha256=hashlib.sha256(body).hexdigest()))
        self.assertEqual(path.read_bytes(), body)
        self.assertEqual(seen[0][1]["Range"], "bytes=4000-")

    async def test_a_server_that_ignores_the_range_request_restarts_from_the_beginning(self) -> None:
        body = os.urandom(8000)
        (images_dir() / "x-1.0.iso.part").write_bytes(b"stale partial data")
        self.serve(FakeResponse(body, status=200))
        path = await download(self.image(body, sha256=hashlib.sha256(body).hexdigest()))
        self.assertEqual(path.read_bytes(), body, "the stale bytes must not be kept in front of the full file")

    async def test_the_total_in_progress_reports_includes_the_resumed_part(self) -> None:
        body = os.urandom((1 << 20) + 500)
        (images_dir() / "x-1.0.iso.part").write_bytes(body[:1000])
        self.serve(FakeResponse(body[1000:], status=206))
        totals: list[float | None] = []

        async def progress(done: float, total: float | None, message: str) -> None:
            totals.append(total)

        await download(self.image(body), progress)
        await asyncio.sleep(0.05)
        self.assertIn(len(body), totals)

    async def test_without_a_content_length_the_expected_size_is_used_for_progress(self) -> None:
        body = os.urandom(2000)
        self.serve(FakeResponse(body, length=None))
        totals: list[float | None] = []

        async def progress(done: float, total: float | None, message: str) -> None:
            totals.append(total)

        await download(self.image(body, size=len(body)), progress)
        await asyncio.sleep(0.05)
        self.assertIn(len(body), totals)

    async def test_a_connection_that_ends_early_is_an_error_and_keeps_the_partial_file(self) -> None:
        body = os.urandom(6000)
        self.serve(FakeResponse(body[:2500], length=str(len(body))))  # the server promised 6000 bytes
        with self.assertRaisesRegex(RuntimeError, "stopped early \\(2,500 of 6,000 bytes\\). Run it again to resume"):
            await download(self.image(body))
        self.assertFalse((images_dir() / "x-1.0.iso").exists(), "a truncated image is never handed out")
        self.assertEqual((images_dir() / "x-1.0.iso.part").read_bytes(), body[:2500])
        # The next attempt resumes where it stopped.
        seen = self.serve(FakeResponse(body[2500:], status=206))
        path = await download(self.image(body))
        self.assertEqual((path.read_bytes(), seen[0][1]["Range"]), (body, "bytes=2500-"))

    async def test_a_partial_file_that_is_already_complete_is_finished_without_a_download(self) -> None:
        body = os.urandom(3000)
        (images_dir() / "x-1.0.iso.part").write_bytes(body)

        def range_not_satisfiable(request: Any, timeout: float | None = None) -> Any:
            raise urllib.error.HTTPError(request.full_url, 416, "Range Not Satisfiable", {}, None)

        with mock.patch("parallels_mcp.systems.urllib.request.urlopen", new=range_not_satisfiable):
            path = await download(self.image(body, sha256=hashlib.sha256(body).hexdigest()))
        self.assertEqual(path.read_bytes(), body)

    async def test_network_errors_propagate_and_keep_the_partial_file_for_resuming(self) -> None:
        def failing(request: Any, timeout: float | None = None) -> Any:
            raise OSError("connection reset")

        with mock.patch("parallels_mcp.systems.urllib.request.urlopen", new=failing):
            with self.assertRaisesRegex(OSError, "connection reset"):
                await download(self.image(b""))
        self.assertFalse((images_dir() / "x-1.0.iso").exists())


# ================================================================================================
# Creating a VM
# ================================================================================================


class FakeVmRunner:
    """Fake ``prlctl list``: the VM list grows when the fake prlctl runs ``create``."""

    def __init__(self, existing: list[str]) -> None:
        self.rows = [{"uuid": f"00000000-0000-0000-0000-{i:012d}", "name": name, "status": "stopped"} for i, name in enumerate(existing)]
        self.fail_listing_after_create = False
        self.created = False

    async def __call__(self, *args: str, timeout: float) -> Any:
        if args == ("list", "-a", "-j"):
            if self.created and self.fail_listing_after_create:
                raise RuntimeError("prlctl list failed")
            return self.rows
        raise AssertionError(args)


class CreateVmTestCase(SystemsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.runner = FakeVmRunner(["Windows 11", "Existing VM"])
        self.vms = VmService(self.runner)
        self.calls: list[tuple[tuple[str, ...], float]] = []
        self.fail_on: str | None = None

        async def fake_prlctl(*args: str, timeout: float = 30.0, **kwargs: Any) -> CommandResult:
            self.calls.append((args, timeout))
            if args[0] == "create" and self.fail_on != "create":
                self.runner.created = True
                self.runner.rows.append({"uuid": UUID_NEW, "name": args[1], "status": "stopped"})
            if self.fail_on == args[0]:
                return CommandResult(args=("prlctl", *args), returncode=1, stdout="", stderr=f"{args[0]} failed")
            return CommandResult(args=("prlctl", *args), returncode=0, stdout="", stderr="")

        patcher = mock.patch("parallels_mcp.systems.run_prlctl", new=fake_prlctl)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.iso = self.home / "installer.iso"
        self.iso.write_bytes(b"iso")
        self.ipsw = self.home / "restore.IPSW"
        self.ipsw.write_bytes(b"ipsw")

    @property
    def commands(self) -> list[tuple[str, ...]]:
        return [args for args, _ in self.calls]

    def timeout_of(self, command: str) -> float:
        return next(timeout for args, timeout in self.calls if args[0] == command)


class CreateVmValidationTests(CreateVmTestCase):
    async def test_a_blank_name_is_refused(self) -> None:
        for name in ("", "   ", "\n"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "name must not be empty"):
                    await create_vm(self.vms, name, image_path=str(self.iso))
        self.assertEqual(self.calls, [])

    async def test_a_name_already_in_use_is_refused_case_insensitively(self) -> None:
        for name in ("Existing VM", "existing vm", "  EXISTING VM  ", "windows 11"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "already exists"):
                    await create_vm(self.vms, name, image_path=str(self.iso))
        self.assertEqual(self.calls, [])

    async def test_an_unknown_system_lists_the_choices(self) -> None:
        with self.assertRaises(ValueError) as caught:
            await create_vm(self.vms, "New", system="beos")
        message = str(caught.exception)
        self.assertIn("Unknown system 'beos'", message)
        for key in CATALOG:
            self.assertIn(key, message)
        self.assertIn("image_path", message)
        self.assertEqual(self.calls, [])

    async def test_a_system_or_an_image_is_required(self) -> None:
        with self.assertRaisesRegex(ValueError, "Pass system .* or image_path"):
            await create_vm(self.vms, "New")
        self.assertEqual(self.calls, [])

    async def test_a_missing_image_file_is_refused(self) -> None:
        with self.assertRaisesRegex(FileNotFoundError, "No such image"):
            await create_vm(self.vms, "New", image_path=str(self.home / "missing.iso"))
        with self.assertRaises(FileNotFoundError):
            await create_vm(self.vms, "New", image_path=str(self.home))  # a folder is not an image
        self.assertEqual(self.calls, [])

    async def test_validation_happens_before_anything_is_downloaded_or_resolved(self) -> None:
        resolver = mock.AsyncMock()
        with mock.patch.dict(CATALOG, {"ubuntu-24.04": SystemEntry("ubuntu-24.04", "x", "linux", "iso", "ubuntu", resolver, {})}):
            with self.assertRaises(ValueError):
                await create_vm(self.vms, "Existing VM", system="ubuntu-24.04")
        resolver.assert_not_awaited()


class CreateVmFromIsoTests(CreateVmTestCase):
    async def test_an_iso_creates_configures_attaches_and_starts_the_vm(self) -> None:
        result = await create_vm(self.vms, "Dev Box", image_path=str(self.iso))
        iso = str(self.iso.resolve())
        self.assertEqual(
            self.commands,
            [
                ("create", "Dev Box", "--distribution", "linux"),
                ("set", "Dev Box", "--device-set", "hdd0", "--size", str(64 * 1024)),
                ("set", "Dev Box", "--device-set", "cdrom0", "--image", iso, "--connect"),
                ("set", "Dev Box", "--cpus", "4", "--memsize", "4096"),
                ("start", "Dev Box"),
            ],
        )
        self.assertEqual(self.timeout_of("create"), 120.0)
        self.assertEqual(self.timeout_of("start"), 600.0)
        self.assertIsInstance(result, CreateResult)
        self.assertEqual((result.name, result.uuid, result.system, result.image, result.started), ("Dev Box", UUID_NEW, None, iso, True))
        self.assertEqual(result.message, "Created Dev Box (4 CPUs, 4096 MB) from installer.iso and started it.")
        self.assertEqual(len(result.next_steps), 3)
        self.assertTrue(any("vm_screenshot" in step for step in result.next_steps))
        self.assertTrue(any("vm_install_tools" in step for step in result.next_steps))

    async def test_the_name_is_trimmed(self) -> None:
        result = await create_vm(self.vms, "  Dev Box  ", image_path=str(self.iso))
        self.assertEqual(result.name, "Dev Box")
        self.assertTrue(all(args[1] == "Dev Box" for args in self.commands))

    async def test_hardware_can_be_overridden(self) -> None:
        await create_vm(self.vms, "Big", image_path=str(self.iso), cpus=8, memory_mb=16384, disk_gb=128)
        self.assertIn(("set", "Big", "--device-set", "hdd0", "--size", str(128 * 1024)), self.commands)
        self.assertIn(("set", "Big", "--cpus", "8", "--memsize", "16384"), self.commands)

    async def test_the_distribution_can_be_named(self) -> None:
        await create_vm(self.vms, "Deb", image_path=str(self.iso), distribution="debian")
        self.assertEqual(self.commands[0], ("create", "Deb", "--distribution", "debian"))

    async def test_start_false_leaves_the_vm_stopped(self) -> None:
        result = await create_vm(self.vms, "Quiet", image_path=str(self.iso), start=False)
        self.assertNotIn("start", [args[0] for args in self.commands])
        self.assertFalse(result.started)
        self.assertTrue(result.message.endswith("from installer.iso."))
        self.assertNotIn("and started it", result.message)

    async def test_headless_adds_the_startup_view_before_starting(self) -> None:
        await create_vm(self.vms, "Hidden", image_path=str(self.iso), headless=True)
        names = [args[0] for args in self.commands]
        self.assertLess(self.commands.index(("set", "Hidden", "--startup-view", "headless")), names.index("start"))

    async def test_a_relative_image_path_and_a_tilde_are_resolved(self) -> None:
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            await create_vm(self.vms, "Rel", image_path="~/installer.iso")
        self.assertIn(str(self.iso.resolve()), self.commands[2])

    async def test_the_uuid_is_none_when_the_new_vm_cannot_be_looked_up(self) -> None:
        self.runner.fail_listing_after_create = True
        result = await create_vm(self.vms, "Lost", image_path=str(self.iso))
        self.assertIsNone(result.uuid)
        self.assertTrue(result.started)

    async def test_a_failing_step_stops_everything_after_it(self) -> None:
        for step, expected_last in (("create", "create"), ("set", "set"), ("start", "start")):
            with self.subTest(step=step):
                self.calls.clear()
                self.fail_on = step
                with self.assertRaises(PrlCommandError) as caught:
                    await create_vm(self.vms, f"VM {step}", image_path=str(self.iso))
                self.assertIn(f"{step} failed", str(caught.exception))
                self.assertEqual(self.commands[-1][0], expected_last)
                if step == "create":
                    self.assertEqual(len(self.commands), 1)
                if step == "set":
                    self.assertEqual(len(self.commands), 2, "the disk size is the first set and it failed")

    async def test_progress_is_not_required(self) -> None:
        self.assertTrue((await create_vm(self.vms, "NoProgress", image_path=str(self.iso), progress=None)).started)


class CreateVmFromIpswTests(CreateVmTestCase):
    async def test_a_restore_image_creates_a_macos_vm_with_a_long_timeout(self) -> None:
        result = await create_vm(self.vms, "Mac", image_path=str(self.ipsw))
        self.assertEqual(
            self.commands,
            [
                ("create", "Mac", "-o", "macos", "--restore-image", str(self.ipsw.resolve())),
                ("set", "Mac", "--cpus", "4", "--memsize", "8192"),
                ("start", "Mac"),
            ],
        )
        self.assertEqual(self.timeout_of("create"), 3600.0)
        self.assertEqual(result.message, "Created Mac (4 CPUs, 8192 MB) from restore.IPSW and started it.")
        self.assertEqual(len(result.next_steps), 2)
        self.assertTrue(any("Setup Assistant" in step for step in result.next_steps))

    async def test_no_disk_or_cdrom_steps_for_macos(self) -> None:
        await create_vm(self.vms, "Mac", image_path=str(self.ipsw), disk_gb=100)
        self.assertFalse(any("hdd0" in args or "cdrom0" in args for args in self.commands))

    async def test_the_extension_check_ignores_case(self) -> None:
        upper = self.home / "RESTORE.IPSW"
        upper.write_bytes(b"x")
        await create_vm(self.vms, "Mac2", image_path=str(upper))
        self.assertEqual(self.commands[0][2:4], ("-o", "macos"))

    async def test_progress_announces_the_slow_creation_step(self) -> None:
        messages: list[str] = []

        async def progress(done: float, total: float | None, message: str) -> None:
            messages.append(message)

        await create_vm(self.vms, "Mac", image_path=str(self.ipsw), progress=progress)
        self.assertTrue(any("Creating the macOS VM" in m for m in messages))


class CreateVmFromCatalogTests(CreateVmTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.image = ResolvedImage(
            system="ubuntu-24.04", name="Ubuntu 24.04.2 LTS Desktop", url="https://x/u.iso", filename="ubuntu-24.04.2-desktop-amd64.iso",
            kind="iso", distribution="ubuntu", sha256=SHA_A, size=5_000_000,
        )
        self.resolver = mock.AsyncMock(return_value=self.image)
        self.downloaded = images_dir() / self.image.filename
        self.downloaded.write_bytes(b"cached iso")
        entry = SystemEntry("ubuntu-24.04", "Ubuntu 24.04 LTS Desktop", "linux", "iso", "ubuntu", self.resolver, {"cpus": 6, "memory_mb": 6144, "disk_gb": 80})
        patcher = mock.patch.dict(CATALOG, {"ubuntu-24.04": entry})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fetch = mock.AsyncMock(return_value=self.downloaded)
        patcher = mock.patch("parallels_mcp.systems.download", new=self.fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_the_image_is_resolved_downloaded_and_used_with_the_systems_defaults(self) -> None:
        result = await create_vm(self.vms, "Ubuntu Box", system="ubuntu-24.04")
        self.resolver.assert_awaited_once()
        self.fetch.assert_awaited_once()
        self.assertEqual(self.fetch.await_args.args[0], self.image)
        self.assertEqual(
            self.commands,
            [
                ("create", "Ubuntu Box", "--distribution", "ubuntu"),
                ("set", "Ubuntu Box", "--device-set", "hdd0", "--size", str(80 * 1024)),
                ("set", "Ubuntu Box", "--device-set", "cdrom0", "--image", str(self.downloaded), "--connect"),
                ("set", "Ubuntu Box", "--cpus", "6", "--memsize", "6144"),
                ("start", "Ubuntu Box"),
            ],
        )
        self.assertEqual((result.system, result.image, result.uuid), ("ubuntu-24.04", str(self.downloaded), UUID_NEW))

    async def test_explicit_hardware_beats_the_defaults(self) -> None:
        await create_vm(self.vms, "Small", system="ubuntu-24.04", cpus=2, memory_mb=2048, disk_gb=20)
        self.assertIn(("set", "Small", "--device-set", "hdd0", "--size", str(20 * 1024)), self.commands)
        self.assertIn(("set", "Small", "--cpus", "2", "--memsize", "2048"), self.commands)

    async def test_progress_announces_the_fetch_and_is_handed_to_the_download(self) -> None:
        messages: list[tuple[float, float | None, str]] = []

        async def progress(done: float, total: float | None, message: str) -> None:
            messages.append((done, total, message))

        await create_vm(self.vms, "Ubuntu Box", system="ubuntu-24.04", progress=progress)
        self.assertEqual(messages[0], (0, 5_000_000, "Fetching Ubuntu 24.04.2 LTS Desktop"))
        self.assertIs(self.fetch.await_args.args[1], progress)

    async def test_an_image_path_beats_the_download_but_keeps_the_systems_defaults(self) -> None:
        await create_vm(self.vms, "Mine", system="ubuntu-24.04", image_path=str(self.iso))
        self.resolver.assert_not_awaited()
        self.fetch.assert_not_awaited()
        self.assertEqual(self.commands[0], ("create", "Mine", "--distribution", "ubuntu"))
        self.assertIn(("set", "Mine", "--cpus", "6", "--memsize", "6144"), self.commands)

    async def test_resolver_and_download_errors_stop_before_any_prlctl_command(self) -> None:
        self.resolver.side_effect = RuntimeError("No Ubuntu 24.04 desktop image found")
        with self.assertRaisesRegex(RuntimeError, "No Ubuntu"):
            await create_vm(self.vms, "Fail1", system="ubuntu-24.04")
        self.resolver.side_effect = None
        self.fetch.side_effect = RuntimeError("Checksum mismatch")
        with self.assertRaisesRegex(RuntimeError, "Checksum mismatch"):
            await create_vm(self.vms, "Fail2", system="ubuntu-24.04")
        self.assertEqual(self.calls, [])

    async def test_a_macos_catalog_entry_takes_the_ipsw_route(self) -> None:
        ipsw_image = ResolvedImage("macos", "macOS 15.6", "https://x/m.ipsw", "m.ipsw", "ipsw", "macos")
        entry = SystemEntry("macos", "macOS", "macos", "ipsw", "macos", mock.AsyncMock(return_value=ipsw_image), {"cpus": 4, "memory_mb": 8192})
        with mock.patch.dict(CATALOG, {"macos": entry}):
            self.fetch.return_value = self.ipsw
            await create_vm(self.vms, "MacFromCatalog", system="macos")
        self.assertEqual(self.commands[0][:5], ("create", "MacFromCatalog", "-o", "macos", "--restore-image"))


class CreateResultTests(unittest.TestCase):
    def test_the_result_model_is_strict(self) -> None:
        result = CreateResult(name="x", uuid=None, system=None, image="/i", started=False, message="m", next_steps=[])
        self.assertIsNone(result.uuid)
        with self.assertRaises(ValueError):
            CreateResult(name="x", uuid=None, system=None, image="/i", started=False, message="m", next_steps=[], extra="nope")  # type: ignore[call-arg]


if __name__ == "__main__":
    unittest.main()
