import asyncio
import contextlib
import errno
import io
import os
from pathlib import Path
import socket
import stat
import tarfile
import tempfile
import threading
import unittest
from unittest import mock
import warnings
from typing import Any

from parallels_mcp import transfer
from parallels_mcp.guest import ISOLATED_MESSAGE, GuestExecResult, GuestService
from parallels_mcp.prl import BinaryCommandResult, CommandResult
from parallels_mcp.transfer import FileTransferResult, FileTransferService
from parallels_mcp.vm import VmService
from tests.isolation_home import default_vm_home


@contextlib.contextmanager
def without_extraction_filters():
    """Run transfer as it would on a Python build whose tarfile has no extraction filters.

    This patches transfer's flag instead of deleting tarfile.data_filter: on Python 3.14 extractall()'s default
    filter is looked up by that name, so deleting it breaks every extraction with a NameError.
    """

    with mock.patch.object(transfer, "_HAS_FILTERS", False), warnings.catch_warnings():
        # Pythons that do have filters warn when extractall() is called without one, as the fallback does.
        warnings.simplefilter("ignore", DeprecationWarning)
        yield


def refusing_hard_links():
    """A destination that cannot hold hard links (exFAT, some network shares): os.link() fails there."""
    return mock.patch("os.link", side_effect=PermissionError(errno.EPERM, "Operation not permitted"))


def open_fd_count() -> int:
    return len(os.listdir("/dev/fd"))


async def _inline(func, /, *args, **kwargs):
    return func(*args, **kwargs)


def run_with_timeout(work, timeout: float = 5.0, fifos: tuple[Path, ...] = ()) -> dict[str, Any]:
    """Run ``work`` on a daemon thread with asyncio.to_thread made inline, so a blocked open cannot hang the suite.

    On a timeout each FIFO in ``fifos`` is opened for writing once, which releases a reader stuck in open(), and
    the box says ``hung``. Otherwise it holds ``result`` or ``error``.
    """

    box: dict[str, Any] = {}

    def run() -> None:
        try:
            with mock.patch("parallels_mcp.transfer.asyncio.to_thread", _inline):
                box["result"] = work()
        except BaseException as exc:
            box["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        box["hung"] = True
        for fifo in fifos:
            try:
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
        worker.join(timeout)
    return box


class FakeJsonRunner:
    async def __call__(self, *args: str, timeout: float):
        if args == ("list", "-a", "-j"):
            return [
                {"uuid": "11111111-1111-1111-1111-111111111111", "name": "Windows 11", "status": "running"},
                {"uuid": "22222222-2222-2222-2222-222222222222", "name": "Ubuntu", "status": "running"},
            ]
        if args == ("list", "-i", "-j", "11111111-1111-1111-1111-111111111111"):
            return [{
                "uuid": "11111111-1111-1111-1111-111111111111",
                "name": "Windows 11",
                "status": "running",
                "os": "win-11",
                "Home": default_vm_home(),
            }]
        if args == ("list", "-i", "-j", "22222222-2222-2222-2222-222222222222"):
            return [{
                "uuid": "22222222-2222-2222-2222-222222222222",
                "name": "Ubuntu",
                "status": "running",
                "os": "ubuntu-22.04",
                "Home": default_vm_home(),
            }]
        raise AssertionError(args)


class FakeBinaryRunner:
    def __init__(self, stdout_bytes: bytes = b"") -> None:
        self.calls: list[tuple[tuple[str, ...], Any]] = []
        self.stdout_bytes = stdout_bytes

    async def __call__(self, *args: str, timeout: float, stdin: Any = None) -> BinaryCommandResult:
        self.calls.append((args, stdin))
        return BinaryCommandResult(
            args=("prlctl", *args),
            returncode=0,
            stdout_bytes=self.stdout_bytes,
            stderr_bytes=b"",
        )


class FakeGuestRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    async def __call__(self, *args: str, timeout: float, stdin: Any = None) -> CommandResult:
        self.calls.append(args)
        stdout = ""
        if len(args) == 3 and "loginctl" in args[2]:  # who is signed in to the Linux desktop
            stdout = "session alice 1000 /home/alice wayland - wayland-0 no\n"
        return CommandResult(args=("prlctl", *args), returncode=0, stdout=stdout, stderr="")


class FileTransferServiceTests(unittest.TestCase):
    def _isolated_vm_runner(self, iso_home: str) -> type:
        home = iso_home

        class IsolatedJsonRunner(FakeJsonRunner):
            async def __call__(self, *args: str, timeout: float):
                if args[0:3] == ("list", "-i", "-j"):
                    rows = await super().__call__(*args, timeout=timeout)
                    rows[0]["Home"] = home
                    return rows
                return await super().__call__(*args, timeout=timeout)

        return IsolatedJsonRunner

    def test_copy_from_guest_refuses_injected_runner_when_isolated(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vmb-txfer-iso-") as home:
            Path(home, "config.pvs").write_text(
                "<ParallelsVirtualMachine><Settings><IsolatedVm>1</IsolatedVm></Settings></ParallelsVirtualMachine>",
                encoding="utf-8",
            )
            bin_runner = FakeBinaryRunner(stdout_bytes=b"unused")
            vms = VmService(self._isolated_vm_runner(home)())
            guest = GuestService(vms, FakeGuestRunner())
            service = FileTransferService(vms, guest, bin_runner)
            with self.assertRaises(RuntimeError) as caught:
                asyncio.run(service.copy_from_guest("Ubuntu", "/tmp/data.txt", Path(tempfile.mkdtemp()) / "out.txt"))
            self.assertEqual(str(caught.exception), ISOLATED_MESSAGE)
            self.assertEqual(bin_runner.calls, [])

    def test_copy_to_guest_refuses_injected_runner_when_isolated(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vmb-txfer-iso-") as iso_home, tempfile.TemporaryDirectory() as host:
            Path(iso_home, "config.pvs").write_text(
                "<ParallelsVirtualMachine><Settings><IsolatedVm>1</IsolatedVm></Settings></ParallelsVirtualMachine>",
                encoding="utf-8",
            )
            file_path = Path(host) / "sample.txt"
            file_path.write_text("hello transfer")
            bin_runner = FakeBinaryRunner()
            vms = VmService(self._isolated_vm_runner(iso_home)())
            guest = GuestService(vms, FakeGuestRunner())
            service = FileTransferService(vms, guest, bin_runner)
            uuid = "22222222-2222-2222-2222-222222222222"
            mkdir_ok = GuestExecResult(
                vm="Ubuntu",
                uuid=uuid,
                command=["mkdir"],
                returncode=0,
                ok=True,
                stdout="",
                stderr="",
            )

            async def fake_execute(*_args: object, **_kwargs: object) -> GuestExecResult:
                return mkdir_ok

            # Isolation is checked before the host tree is read into an archive.
            with (
                mock.patch.object(guest, "execute", side_effect=fake_execute),
                mock.patch.object(
                    FileTransferService, "_write_tar_file", side_effect=AssertionError("read the host tree first")
                ),
            ):
                with self.assertRaises(RuntimeError) as caught:
                    asyncio.run(
                        service.copy_to_guest("Ubuntu", file_path, "/tmp/sample.txt", _background=False)
                    )
            self.assertEqual(str(caught.exception), ISOLATED_MESSAGE)
            self.assertEqual(bin_runner.calls, [])

    def test_copy_to_guest_single_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "sample.txt"
            file_path.write_text("hello transfer")

            vms = VmService(FakeJsonRunner())
            guest = GuestService(vms, FakeGuestRunner())
            bin_runner = FakeBinaryRunner()
            service = FileTransferService(vms, guest, bin_runner)

            result = asyncio.run(service.copy_to_guest("Windows 11", file_path, r"C:\Temp\sample.txt"))
            self.assertEqual(result.bytes, len("hello transfer"))
            self.assertEqual(result.source, str(file_path.resolve()))
            self.assertEqual(result.destination, r"C:\Temp\sample.txt")

            # Check that tar extraction was invoked with tar.exe on Windows
            args, stdin = bin_runner.calls[0]
            self.assertIn("tar.exe", args)
            self.assertIn("-xf", args)
            # Check tar payload
            with tarfile.open(fileobj=io.BytesIO(stdin), mode="r") as t:
                self.assertIn("sample.txt", t.getnames())
                self.assertEqual(t.extractfile("sample.txt").read(), b"hello transfer")

    def test_copy_from_guest_single_file(self) -> None:
        # Build simulated tar output from guest
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            data = b"remote content"
            ti = tarfile.TarInfo(name="remote.txt")
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))

        with tempfile.TemporaryDirectory() as tmpdir:
            out_file = Path(tmpdir) / "retrieved.txt"
            vms = VmService(FakeJsonRunner())
            guest = GuestService(vms, FakeGuestRunner())
            bin_runner = FakeBinaryRunner(stdout_bytes=buf.getvalue())
            service = FileTransferService(vms, guest, bin_runner)

            result = asyncio.run(service.copy_from_guest("Windows 11", r"C:\Temp\remote.txt", out_file))
            self.assertEqual(result.bytes, len("remote content"))
            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.read_text(), "remote content")

    def test_copy_to_guest_omits_symlinks_that_point_outside_the_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            outside = root / "secret.txt"
            outside.write_text("secret")
            src = root / "project"
            src.mkdir()
            (src / "keep.txt").write_text("keep")
            (src / "leak").symlink_to(outside)
            (src / "leak_rel").symlink_to("../secret.txt")
            (src / "inside").symlink_to("keep.txt")

            vms = VmService(FakeJsonRunner())
            guest = GuestService(vms, FakeGuestRunner())
            bin_runner = FakeBinaryRunner()
            service = FileTransferService(vms, guest, bin_runner)
            asyncio.run(service.copy_to_guest("Ubuntu", src, "/tmp/project"))
            _args, stdin = bin_runner.calls[0]
            with tarfile.open(fileobj=io.BytesIO(stdin), mode="r") as archive:
                names = set(archive.getnames())
                self.assertIn("keep.txt", names)
                self.assertNotIn("leak", names)
                self.assertNotIn("leak_rel", names)
                self.assertIn("inside", names)
                inside = archive.getmember("inside")
                self.assertTrue(inside.issym())
                self.assertEqual(inside.linkname, "keep.txt")

    def test_copy_to_guest_omits_a_symlink_whose_stored_target_escapes_the_archive(self) -> None:
        # Host resolve() lands back inside the tree, but the stored target still
        # walks out of the archive root when the guest extracts it.
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "project"
            (src / "a" / "b").mkdir(parents=True)
            (src / "keep.txt").write_text("keep")
            (src / "a" / "b" / "link").symlink_to("../../../project/keep.txt")
            (src / "inside_up").symlink_to("a/../keep.txt")

            vms = VmService(FakeJsonRunner())
            bin_runner = FakeBinaryRunner()
            service = FileTransferService(vms, GuestService(vms, FakeGuestRunner()), bin_runner)
            result = asyncio.run(service.copy_to_guest("Ubuntu", src, "/tmp/project"))
            _args, stdin = bin_runner.calls[0]
            with tarfile.open(fileobj=io.BytesIO(stdin), mode="r") as archive:
                names = set(archive.getnames())
            self.assertIn("keep.txt", names)
            # "a/.." lands back inside only while "a" is a folder, so a ".." after a name is always left out.
            self.assertNotIn("inside_up", names)
            self.assertNotIn("a/b/link", names)
            self.assertIn("Left out symbolic links", result.message)
            self.assertIn("a/b/link", result.message)
            self.assertIn("inside_up", result.message)

    def test_copy_to_guest_drops_a_file_swapped_for_an_escaping_symlink_before_add(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            outside = root / "secret.txt"
            payload = b"TOP-SECRET-VALUE"
            outside.write_bytes(payload)
            src = root / "project"
            src.mkdir()
            (src / "keep.txt").write_text("keep")
            victim = src / "victim.txt"
            victim.write_bytes(b"plain-file-contents")

            def swap(path: Path) -> None:
                # On macOS /var is a symlink to /private/var, and copy_to
                # resolves the source tree, so string Path equality misses.
                if Path(path).resolve() == victim.resolve():
                    victim.unlink()
                    victim.symlink_to(outside)

            vms = VmService(FakeJsonRunner())
            bin_runner = FakeBinaryRunner()
            service = FileTransferService(vms, GuestService(vms, FakeGuestRunner()), bin_runner)
            with mock.patch("parallels_mcp.transfer._before_tar_add", swap):
                result = asyncio.run(service.copy_to_guest("Ubuntu", src, "/tmp/project"))
            _args, stdin = bin_runner.calls[0]
            self.assertNotIn(payload, stdin)
            with tarfile.open(fileobj=io.BytesIO(stdin), mode="r") as archive:
                names = set(archive.getnames())
                members = {member.name: member for member in archive.getmembers()}
            self.assertIn("keep.txt", names)
            self.assertNotIn("victim.txt", names)
            for member in members.values():
                self.assertFalse(member.issym() and "secret.txt" in (member.linkname or ""))
            self.assertIn("victim.txt", result.message)

    def test_copy_to_guest_drops_a_file_swapped_for_an_escaping_symlink_at_content_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            outside = root / "secret.txt"
            payload = b"TOP-SECRET-VALUE-XXXXXX"
            outside.write_bytes(payload)
            src = root / "project"
            src.mkdir()
            (src / "keep.txt").write_text("keep")
            victim = src / "victim.txt"
            victim.write_bytes(b"plain-file-contents")

            def swap(path: Path) -> None:
                candidate = path if isinstance(path, Path) else Path(path)
                # On macOS /var is a symlink to /private/var, and copy_to
                # resolves the source tree, so string Path equality misses.
                if (
                    candidate.resolve() == victim.resolve()
                    and victim.exists()
                    and not victim.is_symlink()
                ):
                    victim.unlink()
                    victim.symlink_to(outside)

            real_open = tarfile.bltn_open

            def swap_then_open(name, *args, **kwargs):
                swap(Path(name))
                return real_open(name, *args, **kwargs)

            vms = VmService(FakeJsonRunner())
            bin_runner = FakeBinaryRunner()
            service = FileTransferService(vms, GuestService(vms, FakeGuestRunner()), bin_runner)
            with (
                mock.patch("parallels_mcp.transfer._before_tar_content_open", swap),
                mock.patch("tarfile.bltn_open", swap_then_open),
            ):
                result = asyncio.run(service.copy_to_guest("Ubuntu", src, "/tmp/project"))
            _args, stdin = bin_runner.calls[0]
            self.assertNotIn(payload, stdin)
            self.assertNotIn(payload[: len(b"plain-file-contents")], stdin)
            with tarfile.open(fileobj=io.BytesIO(stdin), mode="r") as archive:
                names = set(archive.getnames())
                members = {member.name: member for member in archive.getmembers()}
            self.assertIn("keep.txt", names)
            self.assertNotIn("victim.txt", names)
            for member in members.values():
                self.assertFalse(member.issym() and "secret.txt" in (member.linkname or ""))
            self.assertIn("victim.txt", result.message)

    def test_copy_to_guest_drops_a_file_whose_parent_dir_was_swapped_for_an_escaping_symlink(self) -> None:
        # O_NOFOLLOW on the leaf still follows a parent symlink. Swapping the
        # parent directory for a symlink to an outside directory, between the
        # scan and the open, must not pack that outside file as subdir/victim.txt.
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            outside = root / "outside"
            outside.mkdir()
            payload = b"PARENT-SWAP-OUTSIDE-SECRET"
            (outside / "victim.txt").write_bytes(payload)
            src = root / "project"
            sub = src / "subdir"
            sub.mkdir(parents=True)
            (src / "keep.txt").write_text("keep")
            victim = sub / "victim.txt"
            victim.write_bytes(b"plain-file-contents")

            def swap(path: Path) -> None:
                candidate = path if isinstance(path, Path) else Path(path)
                # On macOS /var is a symlink to /private/var, and copy_to
                # resolves the source tree, so string Path equality misses.
                if (
                    candidate.resolve() == victim.resolve()
                    and not sub.is_symlink()
                    and sub.is_dir()
                ):
                    victim.unlink()
                    os.rmdir(sub)
                    sub.symlink_to(outside, target_is_directory=True)

            vms = VmService(FakeJsonRunner())
            bin_runner = FakeBinaryRunner()
            service = FileTransferService(vms, GuestService(vms, FakeGuestRunner()), bin_runner)
            with mock.patch("parallels_mcp.transfer._before_tar_content_open", swap):
                result = asyncio.run(service.copy_to_guest("Ubuntu", src, "/tmp/project"))
            _args, stdin = bin_runner.calls[0]
            self.assertNotIn(payload, stdin)
            with tarfile.open(fileobj=io.BytesIO(stdin), mode="r") as archive:
                names = set(archive.getnames())
                self.assertEqual(archive.extractfile("keep.txt").read(), b"keep")
            self.assertIn("keep.txt", names)
            self.assertNotIn("subdir/victim.txt", names)
            self.assertIn("subdir/victim.txt (changed while it was being copied)", result.message)

    def test_copy_to_guest_drops_a_file_when_its_parent_dir_is_replaced(self) -> None:
        # O_DIRECTORY succeeds when the parent path is a different real directory.
        # The opened file's device and inode have to match the scan, or the
        # outside bytes are packed as subdir/victim.txt.
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            outside = root / "outside"
            outside.mkdir()
            payload = b"PARENT-REPLACE-OUTSIDE-SECRET"
            (outside / "victim.txt").write_bytes(payload)
            src = root / "project"
            sub = src / "subdir"
            sub.mkdir(parents=True)
            (src / "keep.txt").write_text("keep")
            victim = sub / "victim.txt"
            victim.write_bytes(b"plain-file-contents")
            swapped = False

            def swap(path: Path) -> None:
                nonlocal swapped
                if swapped:
                    return
                candidate = path if isinstance(path, Path) else Path(path)
                # On macOS /var is a symlink to /private/var, and copy_to
                # resolves the source tree, so string Path equality misses.
                if candidate.resolve() == victim.resolve():
                    swapped = True
                    sub.rename(src / "subdir-scanned")
                    outside.rename(sub)

            vms = VmService(FakeJsonRunner())
            bin_runner = FakeBinaryRunner()
            service = FileTransferService(vms, GuestService(vms, FakeGuestRunner()), bin_runner)
            with mock.patch("parallels_mcp.transfer._before_tar_content_open", swap):
                result = asyncio.run(service.copy_to_guest("Ubuntu", src, "/tmp/project"))
            _args, stdin = bin_runner.calls[0]
            self.assertNotIn(payload, stdin)
            with tarfile.open(fileobj=io.BytesIO(stdin), mode="r") as archive:
                names = set(archive.getnames())
            self.assertIn("keep.txt", names)
            self.assertNotIn("subdir/victim.txt", names)
            self.assertIn("subdir/victim.txt (changed while it was being copied)", result.message)

    def test_copy_to_guest_skips_a_fifo_without_blocking(self) -> None:
        # A FIFO opened O_RDONLY without O_NONBLOCK waits forever for a writer
        # and would pin the copy. The copy has to finish quickly and name the
        # FIFO (and a socket beside it) in the skipped list. The worker is a
        # daemon, and the tar build runs on that thread, so a regression fails
        # this test on the timeout instead of hanging the suite.
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "project"
            src.mkdir()
            (src / "keep.txt").write_text("keep")
            os.mkfifo(src / "pipe")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(os.fspath(src / "app.sock"))
            try:
                vms = VmService(FakeJsonRunner())
                bin_runner = FakeBinaryRunner()
                service = FileTransferService(vms, GuestService(vms, FakeGuestRunner()), bin_runner)

                async def inline(func, /, *args, **kwargs):
                    return func(*args, **kwargs)

                box: dict[str, Any] = {}

                def run() -> None:
                    try:
                        with mock.patch("parallels_mcp.transfer.asyncio.to_thread", inline):
                            box["result"] = asyncio.run(
                                service.copy_to_guest("Ubuntu", src, "/tmp/project")
                            )
                    except BaseException as exc:
                        box["error"] = exc

                worker = threading.Thread(target=run, daemon=True)
                worker.start()
                worker.join(5)
                self.assertFalse(
                    worker.is_alive(),
                    "copy_to did not finish within 5s; a FIFO in the source tree blocked the open",
                )
                error = box.get("error")
                if error is not None:
                    self.fail(f"copy_to raised {error!r}")
                result = box["result"]
                _args, stdin = bin_runner.calls[0]
                with tarfile.open(fileobj=io.BytesIO(stdin), mode="r") as archive:
                    names = set(archive.getnames())
                    self.assertEqual(archive.extractfile("keep.txt").read(), b"keep")
                self.assertIn("keep.txt", names)
                self.assertNotIn("pipe", names)
                self.assertNotIn("app.sock", names)
                self.assertIn("pipe (fifo)", result.message)
                self.assertIn("app.sock (socket)", result.message)
            finally:
                sock.close()

    def _service(self) -> tuple[FileTransferService, FakeBinaryRunner]:
        vms = VmService(FakeJsonRunner())
        bin_runner = FakeBinaryRunner()
        return FileTransferService(vms, GuestService(vms, FakeGuestRunner()), bin_runner), bin_runner

    def _copy_to(self, src: Path, fifos: tuple[Path, ...] = ()) -> tuple[FileTransferResult, set[str], bytes]:
        """copy_to_guest on a timeout. Fails on a hang, an error or a leaked fd; returns the message's result,
        the archive's names and its bytes."""

        service, bin_runner = self._service()
        before = open_fd_count()
        box = run_with_timeout(lambda: asyncio.run(service.copy_to_guest("Ubuntu", src, "/tmp/project")), fifos=fifos)
        self.assertNotIn("hung", box, "copy_to did not finish within 5s: an open blocked")
        if "error" in box:
            self.fail(f"copy_to raised {box['error']!r}")
        self.assertEqual(open_fd_count(), before, "copy_to leaked a file descriptor")
        _args, stdin = bin_runner.calls[0]
        with tarfile.open(fileobj=io.BytesIO(stdin), mode="r") as archive:
            names = set(archive.getnames())
        return box["result"], names, stdin

    def test_copy_to_guest_leaves_out_a_symlink_with_dotdot_after_a_name(self) -> None:
        # "up/../../x" from a/l lands at x only while a/up is a folder. If a/up becomes the symlink "..", the
        # same text reaches a level above the destination, so a ".." after a name is never stored.
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "project"
            (src / "a" / "up").mkdir(parents=True)
            (src / "x").write_text("x")
            (src / "a" / "l").symlink_to("up/../../x")
            (src / "a" / "lead").symlink_to("../x")
            result, names, _stdin = self._copy_to(src)
            self.assertNotIn("a/l", names)
            self.assertIn("a/lead", names)
            self.assertIn("a/up", names)
            self.assertIn("Left out symbolic links that point outside the source: a/l", result.message)

    def test_copy_to_guest_drops_a_folder_swapped_for_a_dotdot_symlink_before_add(self) -> None:
        # QA probe p1: a/up was a folder when scanned and is the symlink ".." when it is added. Its own text stays
        # inside, so only the type and inode check against the scan keeps it out.
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "project"
            up = src / "a" / "up"
            up.mkdir(parents=True)
            (src / "keep.txt").write_text("keep")

            def swap(path: Path) -> None:
                if Path(path).resolve() == up.resolve() and not up.is_symlink():
                    up.rmdir()
                    up.symlink_to("..")

            with mock.patch("parallels_mcp.transfer._before_tar_add", swap):
                result, names, _stdin = self._copy_to(src)
            self.assertIn("keep.txt", names)
            self.assertNotIn("a/up", names)
            self.assertIn("a/up (changed while it was being copied)", result.message)

    def test_copy_to_guest_drops_a_link_whose_type_or_inode_changed_since_the_scan(self) -> None:
        # Both replacements point inside, so the target checks pass. A regular file that became a symlink, and a
        # symlink replaced by another one, are still not what the scan saw.
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "project"
            src.mkdir()
            (src / "keep.txt").write_text("keep")
            (src / "other.txt").write_text("other")
            was_file = src / "was-file"
            was_file.write_text("plain")
            relinked = src / "relinked"
            relinked.symlink_to("keep.txt")
            done: set[str] = set()

            def swap(path: Path) -> None:
                name = Path(path).name
                if name in done:
                    return
                if name == "was-file":
                    was_file.unlink()
                    was_file.symlink_to("keep.txt")
                elif name == "relinked":
                    # Made beside the old link and renamed over it, so the filesystem cannot reuse its inode.
                    fresh = src / "relinked.new"
                    fresh.symlink_to("other.txt")
                    os.replace(fresh, relinked)
                done.add(name)

            with mock.patch("parallels_mcp.transfer._before_tar_add", swap):
                result, names, _stdin = self._copy_to(src)
            self.assertIn("keep.txt", names)
            self.assertNotIn("was-file", names)
            self.assertNotIn("relinked", names)
            self.assertIn("was-file (changed while it was being copied)", result.message)
            self.assertIn("relinked (changed while it was being copied)", result.message)

    def test_copy_to_guest_drops_a_folder_replaced_by_another_folder(self) -> None:
        # The new folder opens fine with O_DIRECTORY | O_NOFOLLOW; only its inode differs from the scan.
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "project"
            sub = src / "sub"
            sub.mkdir(parents=True)
            (src / "keep.txt").write_text("keep")
            (sub / "note.txt").write_text("note")
            swapped = False

            def swap(path: Path) -> None:
                nonlocal swapped
                if not swapped and Path(path).resolve() == sub.resolve():
                    swapped = True
                    sub.rename(src.parent / "sub-scanned")
                    sub.mkdir(mode=0o777)

            with mock.patch("parallels_mcp.transfer._before_tar_add", swap):
                result, names, _stdin = self._copy_to(src)
            self.assertIn("keep.txt", names)
            self.assertNotIn("sub", names)
            self.assertNotIn("sub/note.txt", names)
            self.assertIn("sub (changed while it was being copied)", result.message)

    def test_copy_to_guest_omits_a_link_through_a_folder_symlink_that_leaves_the_source(self) -> None:
        # "out/secret.txt" has no ".." and is inside as written; on the host "out" leads outside the source.
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            outside = root / "outside"
            outside.mkdir()
            (outside / "secret.txt").write_text("secret")
            src = root / "project"
            src.mkdir()
            (src / "keep.txt").write_text("keep")
            (src / "out").symlink_to(outside, target_is_directory=True)
            (src / "via").symlink_to("out/secret.txt")
            result, names, _stdin = self._copy_to(src)
            self.assertIn("keep.txt", names)
            self.assertNotIn("out", names)
            self.assertNotIn("via", names)
            self.assertIn("via", result.message)

    def test_copy_to_guest_does_not_block_on_a_file_swapped_for_a_fifo(self) -> None:
        # Swapped before the leaf lstat (the content-open hook), the FIFO is named as one. Swapped after that lstat
        # and before the open, only O_NONBLOCK keeps the open from waiting for a writer. The hook runs before the
        # lstat, so that window is reached by wrapping _add_regular_at.
        real_add = transfer._add_regular_at

        def fifo_after_lstat(archive, parent_fd, leaf, member, skipped):
            if leaf == "victim.txt":
                os.unlink(leaf, dir_fd=parent_fd)
                os.mkfifo(leaf, dir_fd=parent_fd)
            return real_add(archive, parent_fd, leaf, member, skipped)

        for label in ("before lstat", "after lstat"):
            with self.subTest(label), tempfile.TemporaryDirectory() as tmpdir:
                src = Path(tmpdir) / "project"
                src.mkdir()
                (src / "keep.txt").write_text("keep")
                victim = src / "victim.txt"
                victim.write_text("plain")

                def hook(path: Path) -> None:
                    if Path(path).name == "victim.txt" and not stat.S_ISFIFO(victim.lstat().st_mode):
                        victim.unlink()
                        os.mkfifo(victim)

                patch = (
                    mock.patch("parallels_mcp.transfer._before_tar_content_open", hook)
                    if label == "before lstat"
                    else mock.patch("parallels_mcp.transfer._add_regular_at", fifo_after_lstat)
                )
                with patch:
                    result, names, _stdin = self._copy_to(src, fifos=(victim,))
                self.assertIn("keep.txt", names)
                self.assertNotIn("victim.txt", names)
                reason = "fifo" if label == "before lstat" else "changed while it was being copied"
                self.assertIn(f"victim.txt ({reason})", result.message)

    def test_copy_to_guest_reads_file_bytes_through_a_blocking_fd(self) -> None:
        # The open uses O_NONBLOCK; the fd has to be put back to blocking before tarfile reads from it.
        real_addfile = tarfile.TarFile.addfile
        seen: list[tuple[str, bool]] = []

        def record(self, tarinfo, fileobj=None, *args, **kwargs):
            if fileobj is not None:
                seen.append((tarinfo.name, os.get_blocking(fileobj.fileno())))
            return real_addfile(self, tarinfo, fileobj, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "project"
            src.mkdir()
            (src / "keep.txt").write_text("keep")
            with mock.patch.object(tarfile.TarFile, "addfile", record):
                self._copy_to(src)
        self.assertEqual(seen, [("keep.txt", True)])

    def test_copy_to_guest_names_device_nodes_and_other_non_regular_files(self) -> None:
        # Device nodes need root to make, so the leaf lstat (the one taken from the parent fd) reports these kinds.
        kinds = {"tty": stat.S_IFCHR, "disk": stat.S_IFBLK, "odd": 0}
        real_lstat = os.lstat

        def fake_lstat(path, *, dir_fd=None):
            info = real_lstat(path, dir_fd=dir_fd)
            if dir_fd is not None and path in kinds:
                return os.stat_result((kinds[path] | 0o600, *tuple(info)[1:10]))
            return info

        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "project"
            src.mkdir()
            (src / "keep.txt").write_text("keep")
            for name in kinds:
                (src / name).write_text("not really " + name)
            with mock.patch("os.lstat", fake_lstat):
                result, names, _stdin = self._copy_to(src)
        self.assertEqual(names, {"keep.txt"})
        for item in ("tty (device)", "disk (device)", "odd (not a regular file)"):
            self.assertIn(item, result.message)
        self.assertNotIn("Left out", result.message)

    def test_copy_to_guest_message_lists_left_out_links_and_skipped_files_apart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "project"
            src.mkdir()
            (src / "keep").write_text("keep")
            (src / "leak").symlink_to("../secret.txt")
            os.mkfifo(src / "pipe")
            result, names, _stdin = self._copy_to(src)
        self.assertEqual(names, {"keep"})
        self.assertEqual(
            result.message,
            "Transferred 4 bytes from host 'project' to guest '/tmp/project'. "
            "Left out symbolic links that point outside the source: leak. Skipped pipe (fifo)",
        )

    def test_copy_to_guest_refuses_a_fifo_named_as_the_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fifo = Path(tmpdir) / "pipe"
            os.mkfifo(fifo)
            (Path(tmpdir) / "link-to-pipe").symlink_to(fifo)
            for name in ("pipe", "link-to-pipe"):
                with self.subTest(name):
                    service, bin_runner = self._service()
                    before = open_fd_count()
                    box = run_with_timeout(
                        lambda: asyncio.run(service.copy_to_guest("Ubuntu", Path(tmpdir) / name, "/tmp/pipe")),
                        fifos=(fifo,),
                    )
                    self.assertNotIn("hung", box)
                    self.assertIsInstance(box.get("error"), ValueError)
                    self.assertIn("is a fifo, not a regular file or folder", str(box["error"]))
                    self.assertEqual(bin_runner.calls, [])
                    self.assertEqual(open_fd_count(), before)
                    # The archive writer refuses it the same way when called directly.
                    with self.assertRaisesRegex(ValueError, "is a fifo"):
                        FileTransferService._write_tar_file(None, (Path(tmpdir) / name).resolve(), None)

    def test_copy_to_guest_keeps_an_internal_directory_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "project"
            sub = src / "subdir"
            sub.mkdir(parents=True)
            (sub / "note.txt").write_text("note")
            (src / "alias").symlink_to("subdir")
            vms = VmService(FakeJsonRunner())
            bin_runner = FakeBinaryRunner()
            service = FileTransferService(vms, GuestService(vms, FakeGuestRunner()), bin_runner)
            asyncio.run(service.copy_to_guest("Ubuntu", src, "/tmp/project"))
            _args, stdin = bin_runner.calls[0]
            with tarfile.open(fileobj=io.BytesIO(stdin), mode="r") as archive:
                names = set(archive.getnames())
                alias = archive.getmember("alias")
            self.assertIn("subdir/note.txt", names)
            self.assertTrue(alias.issym())
            self.assertEqual(alias.linkname, "subdir")
            self.assertNotIn("alias/note.txt", names)

    def test_copy_to_guest_keeps_a_relative_link_that_stays_inside(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "project"
            (src / "subdir").mkdir(parents=True)
            (src / "keep.txt").write_text("keep")
            (src / "subdir" / "up").symlink_to("../keep.txt")
            vms = VmService(FakeJsonRunner())
            bin_runner = FakeBinaryRunner()
            service = FileTransferService(vms, GuestService(vms, FakeGuestRunner()), bin_runner)
            asyncio.run(service.copy_to_guest("Ubuntu", src, "/tmp/project"))
            _args, stdin = bin_runner.calls[0]
            with tarfile.open(fileobj=io.BytesIO(stdin), mode="r") as archive:
                member = archive.getmember("subdir/up")
            self.assertTrue(member.issym())
            self.assertEqual(member.linkname, "../keep.txt")

    def test_copy_to_guest_refuses_a_parent_directory_archive_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "sample.txt"
            file_path.write_text("x")
            vms = VmService(FakeJsonRunner())
            service = FileTransferService(vms, GuestService(vms, FakeGuestRunner()), FakeBinaryRunner())
            with self.assertRaises(ValueError):
                asyncio.run(service.copy_to_guest("Ubuntu", file_path, "/tmp/.."))

    def test_copy_from_guest_private_file_stays_private_when_umask_is_open(self) -> None:
        info, data = self._file("secret.txt", b"hidden", mode=0o600)
        old = os.umask(0)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                dest = Path(tmpdir) / "secret.txt"
                self._from_guest([(info, data)], "/home/alice/secret.txt", dest)
                self.assertEqual(dest.read_bytes(), b"hidden")
                self.assertEqual(stat.S_IMODE(dest.stat().st_mode) & 0o077, 0)
        finally:
            os.umask(old)

    def test_copy_from_guest_directories_are_not_world_writable(self) -> None:
        nested, no_data = self._dir("proj/sub")
        nested.mode = 0o777
        old = os.umask(0)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                dest = Path(tmpdir) / "out"
                self._from_guest(
                    [
                        self._dir("proj"),
                        (nested, no_data),
                        self._file("proj/sub/note.txt", b"n", mode=0o644),
                        self._file("proj/secret.txt", b"hidden", mode=0o600),
                    ],
                    "/home/alice/proj",
                    dest,
                )
                self.assertEqual(stat.S_IMODE(dest.stat().st_mode) & 0o022, 0)
                self.assertEqual(stat.S_IMODE((dest / "sub").stat().st_mode) & 0o022, 0)
                self.assertEqual(stat.S_IMODE((dest / "secret.txt").stat().st_mode) & 0o077, 0)
                self.assertEqual(stat.S_IMODE((dest / "sub" / "note.txt").stat().st_mode) & 0o777, 0o644)
        finally:
            os.umask(old)

    def test_copy_from_guest_keeps_0700_and_0755_directory_modes_under_umask_zero(self) -> None:
        old = os.umask(0)
        try:
            for label, extraction in self._extraction_paths():
                with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir:
                    private, _ = self._dir("proj/private")
                    private.mode = 0o700
                    public, _ = self._dir("proj/public")
                    public.mode = 0o755
                    dest = Path(tmpdir) / "out"
                    self._from_guest(
                        [
                            self._dir("proj"),
                            (private, None),
                            (public, None),
                            self._file("proj/private/note.txt", b"hidden", mode=0o600),
                            self._file("proj/public/note.txt", b"open", mode=0o644),
                        ],
                        "/home/alice/proj",
                        dest,
                    )
                    self.assertEqual(stat.S_IMODE((dest / "private").stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE((dest / "public").stat().st_mode), 0o755)
                    self.assertEqual(stat.S_IMODE((dest / "private").stat().st_mode) & 0o077, 0)
        finally:
            os.umask(old)

    def test_copy_from_guest_fallback_can_enter_a_0000_folder_and_drops_guest_owners(self) -> None:
        # A guest folder of 0000 has to land with owner access, or _tighten_tree cannot walk into it. The guest's
        # uid, gid and names must not reach chown (tarfile calls it for every member, and acts on it as root).
        owners: list[tuple[str, Any, Any, Any, Any]] = []
        real_chown = tarfile.TarFile.chown

        def record(self, tarinfo, targetpath, numeric_owner):
            owners.append((tarinfo.name, tarinfo.uid, tarinfo.gid, tarinfo.uname, tarinfo.gname))
            return real_chown(self, tarinfo, targetpath, numeric_owner)

        for label, extraction in self._extraction_paths():
            with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir:
                owners.clear()
                locked, _ = self._dir("proj/locked")
                locked.mode = 0o000
                note = self._file("proj/locked/note.txt", b"inside", mode=0o666)
                for info in (locked, note[0]):
                    info.uid, info.gid, info.uname, info.gname = 4242, 4242, "mallory", "wheel"
                dest = Path(tmpdir) / "out"
                try:
                    with mock.patch.object(tarfile.TarFile, "chown", record):
                        self._from_guest([self._dir("proj"), (locked, None), note], "/home/alice/proj", dest)
                    self.assertEqual(stat.S_IMODE((dest / "locked").stat().st_mode), 0o700)
                    self.assertEqual((dest / "locked" / "note.txt").read_bytes(), b"inside")
                    self.assertEqual(stat.S_IMODE((dest / "locked" / "note.txt").stat().st_mode), 0o644)
                finally:
                    if (dest / "locked").exists():
                        os.chmod(dest / "locked", 0o700)  # so the temporary directory can be removed
                self.assertTrue(owners)
                for name, uid, gid, uname, gname in owners:
                    self.assertIn(uid, (None, -1), name)
                    self.assertIn(gid, (None, -1), name)
                    self.assertFalse(uname, name)
                    self.assertFalse(gname, name)

    @unittest.skipUnless(hasattr(tarfile, "fully_trusted_filter"), "needs tarfile extraction filters")
    def test_copy_from_guest_fallback_keeps_folder_modes_where_extractall_defaults_to_data(self) -> None:
        # Python 3.14 extractall() with no filter applies the "data" filter, which drops folder modes. Simulate
        # that default here, so the fallback's explicit filter is checked on 3.12 and 3.13 too.
        with (
            without_extraction_filters(),
            mock.patch.object(tarfile.TarFile, "extraction_filter", staticmethod(tarfile.data_filter)),
            tempfile.TemporaryDirectory() as tmpdir,
        ):
            private, _ = self._dir("proj/private")
            private.mode = 0o700
            dest = Path(tmpdir) / "out"
            self._from_guest(
                [self._dir("proj"), (private, None), self._file("proj/private/note.txt", b"n", mode=0o600)],
                "/home/alice/proj",
                dest,
            )
            self.assertEqual(stat.S_IMODE((dest / "private").stat().st_mode), 0o700)

    def test_copy_from_guest_hard_link_cannot_chain_through_a_refused_link_to_a_symlink(self) -> None:
        # QA probe p4b: proj/a is a hard link to other/x (outside the folder, so refused), and other/x is a symlink
        # to a host file. Where os.link fails, tarfile writes out proj/b's target as found in archive.members; it
        # must find neither the refused link nor the skipped symlink behind it.
        for label, extraction in self._extraction_paths():
            with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir, refusing_hard_links():
                outside = Path(tmpdir) / "secret"
                outside.write_text("HOST-SECRET")
                dest = Path(tmpdir) / "out"
                result = self._from_guest(
                    [
                        self._dir("proj"),
                        self._special("other/x", tarfile.SYMTYPE, str(outside)),
                        self._file("proj/a", b"SAFE"),
                        self._special("proj/a", tarfile.LNKTYPE, "other/x"),
                        self._special("proj/b", tarfile.LNKTYPE, "proj/a"),
                    ],
                    "/home/alice/proj",
                    dest,
                )
                self.assertFalse(os.path.lexists(dest / "b"))
                self.assertTrue(result.message.endswith(": other/x, a, b"), result.message)  # each once, in order

    def test_copy_from_guest_hard_link_cannot_reach_a_second_top_folder_entry(self) -> None:
        # A second "proj" entry (here a symlink to a host file) is never handed to _extract, so it is neither
        # extracted nor skipped. Its name, unchanged, matches the hard link's renamed target "proj". Where os.link
        # fails, tarfile must not find it in archive.members and write it out unfiltered.
        for label, extraction in self._extraction_paths():
            with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir, refusing_hard_links():
                outside = Path(tmpdir) / "secret"
                outside.write_text("HOST-SECRET")
                dest = Path(tmpdir) / "out"
                self._from_guest(
                    [
                        self._dir("proj"),
                        self._file("proj/proj", b"SAFE"),
                        self._special("proj", tarfile.SYMTYPE, str(outside)),
                        self._special("proj/b", tarfile.LNKTYPE, "proj/proj"),
                    ],
                    "/home/alice/proj",
                    dest,
                )
                self.assertFalse((dest / "b").is_symlink())
                self.assertEqual((dest / "b").read_bytes(), b"SAFE")

    def test_copy_to_guest_nonexistent_source_raises(self) -> None:
        vms = VmService(FakeJsonRunner())
        guest = GuestService(vms, FakeGuestRunner())
        service = FileTransferService(vms, guest, FakeBinaryRunner())

        with self.assertRaises(FileNotFoundError):
            asyncio.run(service.copy_to_guest("Windows 11", "/nonexistent/host/file.txt", r"C:\Temp\file.txt"))

    def test_copy_to_guest_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dir_path = Path(tmpdir) / "mydir"
            dir_path.mkdir()
            (dir_path / "subfile.txt").write_text("nested data")

            vms = VmService(FakeJsonRunner())
            runner = FakeGuestRunner()
            guest = GuestService(vms, runner)
            bin_runner = FakeBinaryRunner()
            service = FileTransferService(vms, guest, bin_runner)

            result = asyncio.run(service.copy_to_guest("Windows 11", dir_path, r"C:\Temp\dest"))
            self.assertEqual(result.bytes, len("nested data"))
            args, stdin = bin_runner.calls[0]
            self.assertIn("-C", args)
            self.assertTrue(any(".vmbridge-partial-" in arg for arg in args))
            self.assertNotIn(r"C:\Temp\dest", args)
            self.assertTrue(any(r"C:\Temp\dest" in " ".join(call) for call in runner.calls))

    def test_copy_to_and_from_guest_linux(self) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            data = b"linux data"
            ti = tarfile.TarInfo(name="data.txt")
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))

        with tempfile.TemporaryDirectory() as tmpdir:
            host_file = Path(tmpdir) / "local.txt"
            host_file.write_text("linux host data")

            vms = VmService(FakeJsonRunner())
            guest = GuestService(vms, FakeGuestRunner())
            bin_runner = FakeBinaryRunner(stdout_bytes=buf.getvalue())
            service = FileTransferService(vms, guest, bin_runner)

            # Copy to linux
            res_to = asyncio.run(service.copy_to_guest("Ubuntu", host_file, "/tmp/local.txt"))
            self.assertEqual(res_to.bytes, len("linux host data"))
            args_to, _ = bin_runner.calls[0]
            self.assertIn("tar", args_to)
            self.assertNotIn("tar.exe", args_to)

            # Copy from linux
            dest_file = Path(tmpdir) / "from_linux.txt"
            res_from = asyncio.run(service.copy_from_guest("Ubuntu", "/tmp/data.txt", dest_file))
            self.assertEqual(res_from.bytes, len("linux data"))
            self.assertEqual(dest_file.read_text(), "linux data")

    def _from_guest(self, members: list[tuple[tarfile.TarInfo, bytes | None]], guest_path: str, dest: Path):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            for info, data in members:
                t.addfile(info, io.BytesIO(data) if data is not None else None)
        vms = VmService(FakeJsonRunner())
        guest = GuestService(vms, FakeGuestRunner())
        service = FileTransferService(vms, guest, FakeBinaryRunner(stdout_bytes=buf.getvalue()))
        return asyncio.run(service.copy_from_guest("Ubuntu", guest_path, dest))

    @staticmethod
    def _file(name: str, data: bytes, mode: int = 0o644) -> tuple[tarfile.TarInfo, bytes]:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mode = mode
        return info, data

    @staticmethod
    def _special(name: str, kind: bytes, linkname: str = "") -> tuple[tarfile.TarInfo, None]:
        info = tarfile.TarInfo(name)
        info.type = kind
        info.linkname = linkname
        return info, None

    @staticmethod
    def _dir(name: str) -> tuple[tarfile.TarInfo, None]:
        info = tarfile.TarInfo(name)
        info.type = tarfile.DIRTYPE
        info.mode = 0o755
        return info, None

    @staticmethod
    def _extraction_paths() -> list[tuple[str, Any]]:
        """Each way this Python can extract: with tarfile's filters (when it has them) and the manual fallback."""
        with_filters = [("filters", contextlib.nullcontext)] if hasattr(tarfile, "data_filter") else []
        return with_filters + [("fallback", without_extraction_filters)]

    def test_copy_from_guest_refuses_paths_outside_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "out"
            with self.assertRaises(Exception):
                self._from_guest(
                    [self._special("proj", tarfile.DIRTYPE), self._file("proj/../../escaped.txt", b"x")],
                    "/home/alice/proj",
                    dest,
                )
            self.assertFalse((Path(tmpdir) / "escaped.txt").exists())

    def test_copy_from_guest_skips_outside_links_and_devices(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "out"
            result = self._from_guest(
                [
                    self._special("proj", tarfile.DIRTYPE),
                    self._file("proj/keep.txt", b"kept", mode=0o4777),
                    self._special("proj/passwd", tarfile.SYMTYPE, "/etc/passwd"),
                    self._special("proj/up", tarfile.SYMTYPE, "../../outside"),
                    self._special("proj/tty", tarfile.CHRTYPE),
                    self._special("proj/inner", tarfile.SYMTYPE, "keep.txt"),
                ],
                "/home/alice/proj",
                dest,
            )
            self.assertEqual((dest / "keep.txt").read_bytes(), b"kept")
            self.assertFalse((dest / "keep.txt").stat().st_mode & 0o4000, "setuid bit must not survive")
            self.assertFalse((dest / "passwd").is_symlink())
            self.assertFalse((dest / "up").is_symlink())
            self.assertFalse((dest / "tty").exists())
            self.assertIn("Skipped", result.message)
            for name in ("passwd", "up", "tty"):
                self.assertIn(name, result.message)

    def test_copy_from_guest_single_symlink_is_explained(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaisesRegex(ValueError, "link to '/etc/hostname'"):
                self._from_guest(
                    [self._special("link", tarfile.SYMTYPE, "/etc/hostname")], "/home/alice/link", Path(tmpdir) / "x"
                )

    def test_copy_from_guest_keeps_dot_file_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "bashrc-copy"
            self._from_guest([self._file(".bashrc", b"alias ll='ls -l'")], "/home/alice/.bashrc", dest)
            self.assertEqual(dest.read_bytes(), b"alias ll='ls -l'")

    def test_copy_from_guest_keeps_hard_links(self) -> None:
        # tar stores a second name for the same file as a hard link that names the first member by its archive
        # path ("proj/..."), e.g. cargo's target/debug/<bin> and target/debug/deps/<bin>-<hash>.
        for label, extraction in self._extraction_paths():
            with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir:
                dest = Path(tmpdir) / "out"
                result = self._from_guest(
                    [
                        self._dir("proj"),
                        self._file("proj/a.txt", b"shared"),
                        self._special("proj/b.txt", tarfile.LNKTYPE, "proj/a.txt"),
                        self._dir("proj/target"),
                        self._dir("proj/target/debug"),
                        self._dir("proj/target/debug/deps"),
                        self._file("proj/target/debug/deps/app-1a2b", b"binary", mode=0o755),
                        self._special("proj/target/debug/app", tarfile.LNKTYPE, "proj/target/debug/deps/app-1a2b"),
                        self._file("proj/last.txt", b"after the links"),
                    ],
                    "/home/alice/proj",
                    dest,
                )
                self.assertEqual((dest / "a.txt").read_bytes(), b"shared")
                self.assertEqual((dest / "b.txt").read_bytes(), b"shared")
                self.assertEqual((dest / "target" / "debug" / "deps" / "app-1a2b").read_bytes(), b"binary")
                self.assertEqual((dest / "target" / "debug" / "app").read_bytes(), b"binary")
                self.assertEqual((dest / "last.txt").read_bytes(), b"after the links", "the copy stopped at a link")
                self.assertNotIn("Skipped", result.message)

    def test_copy_from_guest_keeps_hard_links_whatever_the_path_spelling(self) -> None:
        # Names can arrive with a leading "./" or Windows backslashes; a link's target is read the way names are.
        for label, extraction in self._extraction_paths():
            with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir:
                dest = Path(tmpdir) / "out"
                result = self._from_guest(
                    [
                        self._dir("./proj"),
                        self._file("./proj/a.txt", b"dot slash"),
                        self._special("./proj/b.txt", tarfile.LNKTYPE, "./proj/a.txt"),
                        self._file("proj\\win\\c.txt", b"backslash"),
                        self._special("proj\\win\\d.txt", tarfile.LNKTYPE, "proj\\win\\c.txt"),
                        self._special("proj/e.txt", tarfile.LNKTYPE, "proj/x/../a.txt"),
                    ],
                    "/home/alice/proj",
                    dest,
                )
                self.assertEqual((dest / "a.txt").read_bytes(), b"dot slash")
                self.assertEqual((dest / "b.txt").read_bytes(), b"dot slash")
                self.assertEqual((dest / "win" / "c.txt").read_bytes(), b"backslash")
                self.assertEqual((dest / "win" / "d.txt").read_bytes(), b"backslash")
                self.assertEqual((dest / "e.txt").read_bytes(), b"dot slash")
                self.assertNotIn("Skipped", result.message)

    def test_copy_from_guest_copies_hard_links_where_the_filesystem_cannot_link(self) -> None:
        # Where hard links are refused, tarfile writes a copy of the target instead (and filters it a second time).
        for label, extraction in self._extraction_paths():
            with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir, refusing_hard_links():
                dest = Path(tmpdir) / "out"
                result = self._from_guest(
                    [
                        self._dir("proj"),
                        self._file("proj/a.txt", b"shared"),
                        self._special("proj/b.txt", tarfile.LNKTYPE, "proj/a.txt"),
                    ],
                    "/home/alice/proj",
                    dest,
                )
                self.assertEqual((dest / "a.txt").read_bytes(), b"shared")
                self.assertEqual((dest / "b.txt").read_bytes(), b"shared")
                self.assertNotIn("Skipped", result.message)

    def test_copy_from_guest_skips_hard_links_leading_outside_the_folder(self) -> None:
        for label, extraction in self._extraction_paths():
            with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir:
                secret = Path(tmpdir) / "secret.txt"  # next to the destination, so "../secret.txt" would reach it
                secret.write_text("host data")
                dest = Path(tmpdir) / "out"
                result = self._from_guest(
                    [
                        self._dir("proj"),
                        self._file("proj/keep.txt", b"kept"),
                        self._special("proj/absolute", tarfile.LNKTYPE, str(secret)),
                        self._special("proj/dotdot", tarfile.LNKTYPE, "proj/../secret.txt"),
                        self._special("proj/sibling", tarfile.LNKTYPE, "other/file.txt"),
                        self._special("proj/folder", tarfile.LNKTYPE, "proj"),
                        self._file("beside.txt", b"in the archive, but not in the folder"),
                        self._special("proj/beside", tarfile.LNKTYPE, "beside.txt"),
                    ],
                    "/home/alice/proj",
                    dest,
                )
                self.assertEqual((dest / "keep.txt").read_bytes(), b"kept")
                for name in ("absolute", "dotdot", "sibling", "folder", "beside"):
                    self.assertFalse(os.path.lexists(dest / name), name)
                    self.assertIn(name, result.message)
                self.assertEqual(secret.stat().st_nlink, 1, "a hard link to a file outside the copy was made")
                self.assertEqual(secret.read_text(), "host data")

    def test_copy_from_guest_skips_hard_links_that_name_no_earlier_file(self) -> None:
        # tarfile raises KeyError for these half way through, which used to leave a partial copy behind.
        for label, extraction in self._extraction_paths():
            with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir:
                dest = Path(tmpdir) / "out"
                result = self._from_guest(
                    [
                        self._dir("proj"),
                        self._special("proj/dangling", tarfile.LNKTYPE, "proj/nothing-here"),
                        self._special("proj/early", tarfile.LNKTYPE, "proj/late.txt"),
                        self._file("proj/late.txt", b"late"),
                        self._dir("proj/sub"),
                        self._special("proj/to-folder", tarfile.LNKTYPE, "proj/sub"),
                        self._file("proj/after.txt", b"after"),
                    ],
                    "/home/alice/proj",
                    dest,
                )
                self.assertEqual((dest / "late.txt").read_bytes(), b"late")
                self.assertEqual((dest / "after.txt").read_bytes(), b"after")
                self.assertTrue((dest / "sub").is_dir())
                for name in ("dangling", "early", "to-folder"):
                    self.assertFalse(os.path.lexists(dest / name), name)
                self.assertTrue(result.message.endswith(": dangling, early, to-folder"), result.message)

    def test_copy_from_guest_hard_link_cannot_bring_back_a_skipped_symlink(self) -> None:
        # When a hard link's target is not on disk, tarfile finds the target among the members and writes that out.
        # So a link to a symlink that was skipped must not be let through, nor one to a symlink that is only valid
        # where it is (a link would put it in another folder).
        tails = {
            "filters": "passwd, passwd-again, inner-again",
            "fallback": "passwd, passwd-again, x/inner, inner-again",
        }
        for label, extraction in self._extraction_paths():
            with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir:
                dest = Path(tmpdir) / "out"
                result = self._from_guest(
                    [
                        self._dir("proj"),
                        self._special("proj/passwd", tarfile.SYMTYPE, "/etc/passwd"),
                        self._special("proj/passwd-again", tarfile.LNKTYPE, "proj/passwd"),
                        self._dir("proj/x"),
                        self._file("proj/y.txt", b"y"),
                        self._special("proj/x/inner", tarfile.SYMTYPE, "../y.txt"),
                        self._special("proj/inner-again", tarfile.LNKTYPE, "proj/x/inner"),
                    ],
                    "/home/alice/proj",
                    dest,
                )
                self.assertEqual((dest / "y.txt").read_bytes(), b"y")
                for name in ("passwd", "passwd-again", "inner-again"):
                    self.assertFalse(os.path.lexists(dest / name), name)
                self.assertTrue(result.message.endswith(tails[label]), result.message)  # each reported once

    @unittest.skipUnless(hasattr(tarfile, "data_filter"), "needs tarfile extraction filters")
    def test_copy_from_guest_hard_link_cannot_name_a_file_that_was_replaced_by_a_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "out"
            result = self._from_guest(
                [
                    self._dir("proj"),
                    self._file("proj/keep.txt", b"kept"),
                    self._file("proj/a", b"first a"),
                    self._special("proj/a", tarfile.SYMTYPE, "keep.txt"),  # a later member of the same name wins
                    self._special("proj/b", tarfile.LNKTYPE, "proj/a"),
                ],
                "/home/alice/proj",
                dest,
            )
            self.assertTrue((dest / "a").is_symlink())
            self.assertFalse(os.path.lexists(dest / "b"))
            self.assertTrue(result.message.endswith(": b"), result.message)

    def test_copy_from_guest_hard_link_cannot_set_mode_bits_on_the_file_it_shares(self) -> None:
        # A hard link is the same inode as its target, so extracting its (guest-chosen) mode would chmod the target.
        for label, extraction in self._extraction_paths():
            with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir:
                dest = Path(tmpdir) / "out"
                link, no_data = self._special("proj/b.txt", tarfile.LNKTYPE, "proj/a.txt")
                link.mode = 0o4777
                self._from_guest(
                    [self._dir("proj"), self._file("proj/a.txt", b"x"), (link, no_data)], "/home/alice/proj", dest
                )
                for name in ("a.txt", "b.txt"):
                    mode = (dest / name).stat().st_mode
                    self.assertFalse(mode & 0o7022, f"{name} got setuid/setgid/sticky/write bits: {mode:o}")

    def test_copy_from_guest_hard_link_cannot_reach_a_skipped_symlink_that_shadows_its_target(self) -> None:
        # tarfile looks a link's target up by name among all members, skipped ones included. Where the filesystem
        # refuses hard links it then writes out that member, so a symlink "a" that was skipped (after a regular file
        # "a") must not come back as "b".
        for label, extraction in self._extraction_paths():
            with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir, refusing_hard_links():
                dest = Path(tmpdir) / "out"
                result = self._from_guest(
                    [
                        self._dir("proj"),
                        self._file("proj/a", b"first a"),
                        self._special("proj/a", tarfile.SYMTYPE, "/etc/passwd"),
                        self._special("proj/b", tarfile.LNKTYPE, "proj/a"),
                    ],
                    "/home/alice/proj",
                    dest,
                )
                self.assertFalse(os.path.lexists(dest / "b"))
                self.assertTrue(result.message.endswith(": a, b"), result.message)  # each reported once

    @unittest.skipUnless(hasattr(tarfile, "data_filter"), "needs tarfile extraction filters")
    def test_copy_from_guest_keeps_symlinks_that_stay_inside_the_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "out"
            result = self._from_guest(
                [
                    self._dir("proj"),
                    self._file("proj/keep.txt", b"kept"),
                    self._special("proj/inner", tarfile.SYMTYPE, "keep.txt"),
                    self._dir("proj/sub"),
                    self._special("proj/sub/up", tarfile.SYMTYPE, "../keep.txt"),
                ],
                "/home/alice/proj",
                dest,
            )
            self.assertEqual(os.readlink(dest / "inner"), "keep.txt")
            self.assertEqual((dest / "inner").read_bytes(), b"kept")
            self.assertEqual(os.readlink(dest / "sub" / "up"), "../keep.txt")
            self.assertEqual((dest / "sub" / "up").read_bytes(), b"kept")
            self.assertNotIn("Skipped", result.message)

    def test_copy_from_guest_skips_a_symlink_to_etc_passwd(self) -> None:
        for label, extraction in self._extraction_paths():
            with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir:
                dest = Path(tmpdir) / "out"
                result = self._from_guest(
                    [
                        self._dir("proj"),
                        self._file("proj/keep.txt", b"kept"),
                        self._special("proj/passwd", tarfile.SYMTYPE, "/etc/passwd"),
                    ],
                    "/home/alice/proj",
                    dest,
                )
                self.assertEqual((dest / "keep.txt").read_bytes(), b"kept")
                self.assertFalse(os.path.lexists(dest / "passwd"))
                self.assertTrue(result.message.endswith(": passwd"), result.message)

    def test_copy_from_guest_absolute_member_never_lands_outside_destination(self) -> None:
        # Filters re-root an absolute name under the destination and the fallback refuses it; neither may write there.
        for label, extraction in self._extraction_paths():
            with self.subTest(label), extraction(), tempfile.TemporaryDirectory() as tmpdir:
                outside = Path(tmpdir) / "escaped.txt"
                try:
                    self._from_guest(
                        [self._dir("proj"), self._file(str(outside), b"x")], "/home/alice/proj", Path(tmpdir) / "out"
                    )
                except (ValueError, tarfile.TarError):
                    pass  # refused outright
                self.assertFalse(outside.exists())

    @unittest.skipUnless(hasattr(tarfile, "data_filter"), "needs tarfile extraction filters")
    def test_copy_from_guest_says_what_it_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "out"
            result = self._from_guest(
                [self._dir("proj"), self._file("proj/keep.txt", b"kept")]
                + [self._special(f"proj/dev{n}", tarfile.CHRTYPE) for n in range(7)],
                "/home/alice/proj",
                dest,
            )
            self.assertEqual(
                result.message,
                f"Transferred 4 bytes from guest '/home/alice/proj' to host '{result.destination}'. Skipped 7 item(s) "
                "that are not safe to copy (links leading outside the folder, special files): "
                "dev0, dev1, dev2, dev3, dev4 and 2 more",
            )

    def test_copy_from_guest_without_extraction_filters_says_it_skips_every_symlink(self) -> None:
        # Without filters there is no safe way to check where a symlink leads, so none is copied, even one that
        # stays inside the folder; the message must not claim it pointed outside.
        with without_extraction_filters(), tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "out"
            result = self._from_guest(
                [
                    self._dir("proj"),
                    self._file("proj/keep.txt", b"kept"),
                    self._special("proj/inner", tarfile.SYMTYPE, "keep.txt"),
                    self._special("proj/tty", tarfile.CHRTYPE),
                ],
                "/home/alice/proj",
                dest,
            )
            self.assertEqual((dest / "keep.txt").read_bytes(), b"kept")
            self.assertFalse(os.path.lexists(dest / "inner"))
            self.assertTrue(
                result.message.endswith(
                    ". Skipped 2 item(s) that are not safe to copy (symbolic links this Python cannot check, "
                    "links leading outside the folder, special files): inner, tty"
                ),
                result.message,
            )

    def test_extraction_filter_flag_follows_tarfile(self) -> None:
        self.assertEqual(transfer._HAS_FILTERS, hasattr(tarfile, "data_filter"))

    def test_fallback_without_extraction_filters(self) -> None:
        with without_extraction_filters():  # older patch releases have no filters at all
            self.test_copy_from_guest_skips_outside_links_and_devices()
            self.test_copy_from_guest_refuses_paths_outside_destination()
