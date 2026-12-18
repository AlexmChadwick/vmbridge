#!/usr/bin/env python3
"""Exercise the VMBridge tools against a real VM, over the real MCP stdio protocol.

Covers screen, input, commands, files, copies, jobs, clipboard, notes and (with the
flags below) a GUI flow, snapshots and port forwards: about 30 of the 56 tools; the
rest (power, VM creation and deletion, sharing, sign-in) change more than a test VM
should and are covered by unit tests.

    uv run python scripts/integration_test.py --vm "Ubuntu"            # read/act/run/files/jobs/clipboard/notes
    uv run python scripts/integration_test.py --vm "Ubuntu" --gui      # + open an editor, type, save via dialog
    uv run python scripts/integration_test.py --vm "Ubuntu" --manage   # + snapshots, port forward (turns 'manage
                                                                       #   all VMs' on for the run, then restores it)

The VM must be running with Parallels Tools and a signed-in desktop. Everything the
test creates in the guest lives under a temporary folder and is removed; snapshots it
takes are deleted. Exit code is the number of failed checks.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

REPO = Path(__file__).resolve().parent.parent


class Checks:
    def __init__(self) -> None:
        self.rows: list[tuple[str, bool, float, str]] = []

    def add(self, name: str, ok: bool, started: float, note: str = "") -> None:
        self.rows.append((name, ok, time.monotonic() - started, note))
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name:<34} {time.monotonic() - started:6.2f}s  {note[:120]}", flush=True)

    @property
    def failures(self) -> int:
        return sum(1 for _, ok, _, _ in self.rows if not ok)


def text_of(result: Any) -> str:
    from mcp_types import TextContent

    return "\n".join(block.text for block in result.content if isinstance(block, TextContent))


def images_of(result: Any) -> list[bytes]:
    from mcp_types import ImageContent

    return [base64.b64decode(block.data) for block in result.content if isinstance(block, ImageContent)]


def data_of(result: Any) -> Any:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict) and set(structured) == {"result"}:
        return structured["result"]
    if structured is not None:
        return structured
    try:
        return json.loads(text_of(result))
    except json.JSONDecodeError:
        return text_of(result)


async def run(args: argparse.Namespace) -> int:
    from mcp.client import Client
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = {"PARALLELS_DEFAULT_VM": args.vm, "PARALLELS_MCP_NO_ELICIT": "1"}
    for key in ("PARALLELS_MCP_KEYCHAIN", "PARALLELS_MCP_HOME"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    if args.server_python:
        # Run this checkout's server on another interpreter (e.g. a venv with a newer MCP SDK).
        env["PYTHONPATH"] = str(REPO)
        params = StdioServerParameters(command=args.server_python, args=["-m", "parallels_mcp"], env=env, cwd=str(REPO))
    else:
        params = StdioServerParameters(command="uv", args=["run", "--directory", str(REPO), "parallels-pro-mcp"], env=env)
    checks = Checks()
    out_dir = Path(tempfile.mkdtemp(prefix="pmcp-integration-"))
    print(f"Integration test against {args.vm!r}; artifacts in {out_dir}\n")

    restore_manage = None
    if args.manage:
        from parallels_mcp.policy import PolicyStore

        store = PolicyStore()
        restore_manage = store.load().manage_all_vms
        store.update(lambda p: setattr(p, "manage_all_vms", True))

    try:
        async with Client(stdio_client(params)) as client:

            async def call(name: str, arguments: dict[str, Any] | None = None) -> Any:
                return await client.call_tool(name, arguments or {})

            async def check(name: str, tool: str, arguments: dict[str, Any] | None, predicate, note_fn=None) -> Any:
                started = time.monotonic()
                try:
                    result = await call(tool, arguments)
                    for index, image in enumerate(images_of(result)):
                        slug = "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")
                        (out_dir / f"{len(checks.rows) + 1:02d}-{slug}-{index}.png").write_bytes(image)
                    ok = (not result.is_error) and bool(predicate(result))
                    note = (note_fn(result) if note_fn else "") if ok else text_of(result)[:200]
                except Exception as exc:  # report and continue
                    result, ok, note = None, False, f"{type(exc).__name__}: {exc}"
                checks.add(name, ok, started, note)
                return result

            tools = await client.list_tools()
            started = time.monotonic()
            checks.add("tools/list", len(tools.tools) >= 50, started, f"{len(tools.tools)} tools")

            status = await check("agent_status", "agent_status", None, lambda r: data_of(r).get("state") == "running",
                                 lambda r: f"{data_of(r).get('os_family')}, runs as {data_of(r).get('commands', {}).get('runs_as')}")
            family = (data_of(status) or {}).get("os_family", "linux") if status else "linux"
            windows = family == "windows"

            await check("vm_list", "vm_list", None, lambda r: any(v.get("state") for v in (data_of(r) or [])))
            shot = await check("vm_screenshot", "vm_screenshot", None, lambda r: len(images_of(r)) == 1,
                               lambda r: f"{len(images_of(r)[0])} bytes")
            if shot and images_of(shot):
                (out_dir / "screenshot.png").write_bytes(images_of(shot)[0])
            await check("vm_screenshot region (zoom)", "vm_screenshot", {"region": [0, 0, 200, 120]}, lambda r: len(images_of(r)) == 1)
            await check("vm_read_screen", "vm_read_screen", None, lambda r: isinstance(data_of(r).get("lines"), list),
                        lambda r: f"{len(data_of(r)['lines'])} text lines")

            work = r"C:\ProgramData\pmcp-integration" if windows else "/tmp/pmcp-integration"
            await check("vm_run (user)", "vm_run", {"command": "whoami" if windows else "id -un; pwd"},
                        lambda r: data_of(r).get("ok"), lambda r: data_of(r).get("stdout", "").replace("\n", " | "))
            await check("vm_run (admin)", "vm_run", {"command": "whoami" if windows else "id -un", "admin": True},
                        lambda r: data_of(r).get("ok") and ("system" in data_of(r)["stdout"].lower() or data_of(r)["stdout"] == "root"),
                        lambda r: data_of(r).get("stdout", ""))
            tricky = ["a b", "$(echo INJECTED)", "it's", "*", "|", ";"]
            await check("vm_exec exact argv", "vm_exec",
                        {"command": (["cmd.exe", "/c", "echo", "ok"] if windows else ["printf", "%s\\n", *tricky])},
                        lambda r: data_of(r).get("ok") and (windows or data_of(r)["stdout"].split("\n") == tricky))

            if not windows:
                me = (data_of(status) or {}).get("commands", {}).get("runs_as") if status else None
                if me:
                    await check("vm_exec as a named user", "vm_exec", {"command": ["id", "-un"], "user": me},
                                lambda r: data_of(r).get("ok") and data_of(r)["stdout"].strip() == me)

            content = "héllo ✓ $(not run) 'quoted'\nline 2\n"
            path = f"{work}\\notes.txt" if windows else f"{work}/dir with space/notes.txt"
            await check("vm_write_file", "vm_write_file", {"path": path, "content": content}, lambda r: data_of(r).get("bytes_written", 0) > 0)
            await check("vm_read_file", "vm_read_file", {"path": path}, lambda r: data_of(r).get("content") == content)
            await check("vm_list_dir", "vm_list_dir", {"path": work}, lambda r: len(data_of(r).get("entries", [])) >= 1)

            async def read_in_chunks() -> str:
                collected, offset = "", 0
                for _ in range(40):
                    part = data_of(await call("vm_read_file", {"path": path, "offset": offset, "max_bytes": 4}))
                    if part.get("encoding") != "utf-8":
                        raise AssertionError(f"chunk at {offset} came back as {part.get('encoding')}")
                    collected += part["content"]
                    offset += part["bytes_read"]
                    if part["eof"]:
                        return collected
                raise AssertionError("never reached eof")

            started = time.monotonic()
            try:
                chunked = await read_in_chunks()
                checks.add("vm_read_file in 4-byte chunks (UTF-8)", chunked == content, started, "" if chunked == content else repr(chunked[:80]))
            except Exception as exc:
                checks.add("vm_read_file in 4-byte chunks (UTF-8)", False, started, str(exc)[:200])

            host_src = out_dir / "to-guest"
            (host_src / "sub").mkdir(parents=True)
            (host_src / "a.txt").write_text("A")
            (host_src / "sub" / "b.bin").write_bytes(os.urandom(50_000))
            guest_copy = f"{work}\\copy" if windows else f"{work}/copy"
            await check("vm_copy_to_guest (dir)", "vm_copy_to_guest", {"host_path": str(host_src), "guest_path": guest_copy}, lambda r: data_of(r).get("bytes", 0) > 0)
            back = out_dir / "back"
            if not windows:
                await call("vm_exec", {"command": ["ln", "-s", "/etc/passwd", f"{guest_copy}/passwd-link"]})
                await call("vm_exec", {"command": ["ln", "-s", "a.txt", f"{guest_copy}/inner-link"]})
            await check("vm_copy_from_guest (dir)", "vm_copy_from_guest", {"guest_path": guest_copy, "host_path": str(back)},
                        lambda r: (back / "sub" / "b.bin").read_bytes() == (host_src / "sub" / "b.bin").read_bytes()
                        and (windows or ("passwd-link" in data_of(r)["message"] and not (back / "passwd-link").exists()
                                         and (back / "inner-link").is_symlink())),
                        lambda r: data_of(r)["message"][-120:])
            sent = await check("vm_send_to_mac", "vm_send_to_mac", {"guest_path": path}, lambda r: Path(data_of(r)["saved_to"]).exists())
            if sent and not sent.is_error:
                Path(data_of(sent)["saved_to"]).unlink(missing_ok=True)

            await check("vm_clipboard set", "vm_clipboard", {"text": "pmcp clipboard ✓"}, lambda r: data_of(r).get("set"))
            await asyncio.sleep(0.8)
            await check("vm_clipboard get", "vm_clipboard", {}, lambda r: data_of(r).get("text") == "pmcp clipboard ✓")

            job = await check("vm_run background", "vm_run", {"command": ("1..3 | % { \"tick $_\"; Start-Sleep 1 }" if windows else "for i in 1 2 3; do echo tick $i; sleep 1; done; exit 3"), "background": True},
                              lambda r: data_of(r).get("job", {}).get("id"))
            if job and not job.is_error:
                job_id = data_of(job)["job"]["id"]
                await asyncio.sleep(5)
                await check("vm_job_status", "vm_job_status", {"job_id": job_id},
                            lambda r: data_of(r).get("state") == "exited" and "tick 3" in data_of(r).get("output", ""),
                            lambda r: f"exit {data_of(r).get('exit_code')}")
                await check("vm_job_list", "vm_job_list", None, lambda r: any(j.get("id") == job_id for j in data_of(r)))
                await check("vm_job_stop (finished job)", "vm_job_stop", {"job_id": job_id}, lambda r: "already exited" in data_of(r).get("result", ""))
            if not windows:
                long_job = await check("vm_run background (long)", "vm_run", {"command": "sleep 300 & sleep 301; echo never", "background": True},
                                       lambda r: data_of(r).get("job", {}).get("id"))
                if long_job and not long_job.is_error:
                    long_id = data_of(long_job)["job"]["id"]
                    await asyncio.sleep(1.5)
                    await check("vm_job_stop (running job)", "vm_job_stop", {"job_id": long_id}, lambda r: data_of(r).get("result") == "stopped")
                    await check("job's children are gone too", "vm_run", {"command": "pgrep -f 'sleep 30[01]' || echo none"},
                                lambda r: data_of(r).get("stdout", "").strip() == "none")
                    await check("vm_job_status after stop", "vm_job_status", {"job_id": long_id},
                                lambda r: data_of(r).get("state") == "exited" and data_of(r).get("exit_code") == 143)

            await check("agent_notes add", "agent_notes", {"add": "integration test note"}, lambda r: any("integration" in n["text"] for n in data_of(r)["notes"]))
            await check("vm_key", "vm_key", {"keys": "shift", "screenshot": False}, lambda r: True)
            await check("vm_mouse move", "vm_mouse", {"action": "move", "x": 300, "y": 300}, lambda r: True)
            await check("vm_wait seconds", "vm_wait", {"seconds": 0.5}, lambda r: len(images_of(r)) == 1)

            if args.gui:
                await gui_flow(call, check, checks, family, work, out_dir)

            if args.manage:
                snap = await check("snapshot_create", "snapshot_create", {"name": "pmcp-integration"}, lambda r: True)
                await check("snapshot_list", "snapshot_list", None, lambda r: any(s.get("name") == "pmcp-integration" for s in data_of(r)))
                if snap and not snap.is_error:
                    await check("snapshot_delete", "snapshot_delete", {"snapshot": "pmcp-integration", "confirm": True}, lambda r: True)
                fwd = await check("vm_port_forward add", "vm_port_forward", {"action": "add", "host_port": 22987, "vm_port": 22, "name": "pmcp-integration"}, lambda r: True)
                await check("vm_port_forward list", "vm_port_forward", {"action": "list"}, lambda r: any(p.get("name") == "pmcp-integration" for p in data_of(r)))
                if fwd and not fwd.is_error:
                    await check("vm_port_forward remove", "vm_port_forward", {"action": "remove", "name": "pmcp-integration"}, lambda r: True)

            cleanup = f"Remove-Item -Recurse -Force '{work}'" if windows else f"rm -rf '{work}'"
            await check("cleanup", "vm_run", {"command": cleanup, "admin": True}, lambda r: data_of(r).get("ok"))
    finally:
        if restore_manage is not None:
            from parallels_mcp.policy import PolicyStore

            PolicyStore().update(lambda p: setattr(p, "manage_all_vms", restore_manage))

    print(f"\n{len(checks.rows) - checks.failures}/{len(checks.rows)} checks passed. Artifacts: {out_dir}")
    return checks.failures


async def gui_flow(call, check, checks: Checks, family: str, work: str, out_dir: Path) -> None:
    """Open a text editor, type, save through its dialog, verify the file inside the guest."""

    text = "Typed by VMBridge integration test"
    if family == "linux":
        await check("GUI: open Text Editor", "vm_act", {"actions": [
            {"action": "key", "keys": "super"}, {"action": "wait", "seconds": 0.8},
            {"action": "type", "text": "Text Editor"}, {"action": "wait", "seconds": 1.0},
            {"action": "key", "keys": "Return"}, {"action": "wait", "seconds": 2.5},
            # GNOME Text Editor restores the last session; start a fresh document.
            {"action": "key", "keys": "ctrl+n"}, {"action": "wait", "seconds": 1.0}]}, lambda r: True)
        await check("GUI: type", "vm_type", {"text": text, "screenshot": False}, lambda r: True)
        found = await check("GUI: find typed text (OCR)", "vm_find_text", {"text": "VMBridge integration"}, lambda r: data_of(r).get("matches"))
        if found and not found.is_error and data_of(found).get("matches"):
            x, y, w, h = data_of(found)["matches"][0]["box"]
            # Select exactly the words OCR found: from just before the box to just after it.
            await check("GUI: drag-select text", "vm_drag", {"from_x": max(0, x - 2), "from_y": y + h // 2, "to_x": x + w + 2, "to_y": y + h // 2}, lambda r: True)
            await check("GUI: copy selection", "vm_key", {"keys": "ctrl+c", "screenshot": False}, lambda r: True)
            await asyncio.sleep(0.6)
            await check("GUI: clipboard has dragged text", "vm_clipboard", {}, lambda r: "integration" in data_of(r).get("text", ""),
                        lambda r: repr(data_of(r).get("text", ""))[:80])
            await check("GUI: deselect", "vm_key", {"keys": "End", "screenshot": False}, lambda r: True)
        await check("GUI: save dialog", "vm_key", {"keys": "ctrl+shift+s"}, lambda r: True)
        await check("GUI: file name", "vm_act", {"actions": [{"action": "key", "keys": "ctrl+a"}, {"action": "type", "text": "pmcp-gui-test.txt"}]}, lambda r: True)
        await check("GUI: click Save (OCR)", "vm_click_text", {"text": "Save"}, lambda r: True)
        await check("GUI: verify file", "vm_run", {"command": "cat ~/pmcp-gui-test.txt ~/Documents/pmcp-gui-test.txt 2>/dev/null; rm -f ~/pmcp-gui-test.txt ~/Documents/pmcp-gui-test.txt"},
                    lambda r: text in json.loads(r.content[0].text).get("stdout", ""))
        await check("GUI: close editor", "vm_key", {"keys": "ctrl+q"}, lambda r: True)
    elif family == "windows":
        await check("GUI: open Notepad", "vm_act", {"actions": [
            {"action": "key", "keys": "super+r"}, {"action": "wait", "seconds": 1.0},
            {"action": "type", "text": "notepad", "submit": True}, {"action": "wait", "seconds": 2.5}]}, lambda r: True)
        await check("GUI: type", "vm_type", {"text": text, "screenshot": False}, lambda r: True)
        await check("GUI: save dialog", "vm_key", {"keys": "ctrl+s"}, lambda r: True)
        await check("GUI: file name + save", "vm_act", {"actions": [{"action": "type", "text": "%PUBLIC%\\pmcp-gui-test.txt", "submit": True}, {"action": "wait", "seconds": 1.5}]}, lambda r: True)
        await check("GUI: verify file", "vm_run", {"command": "Get-Content $env:PUBLIC\\pmcp-gui-test.txt; Remove-Item $env:PUBLIC\\pmcp-gui-test.txt"},
                    lambda r: text in json.loads(r.content[0].text).get("stdout", ""), )
        await check("GUI: close Notepad", "vm_key", {"keys": "alt+F4"}, lambda r: True)
    elif family == "macos":
        await check("GUI: open TextEdit", "vm_act", {"actions": [
            {"action": "key", "keys": "super+space"}, {"action": "wait", "seconds": 0.8},
            {"action": "type", "text": "TextEdit", "submit": True}, {"action": "wait", "seconds": 3.0},
            {"action": "key", "keys": "super+n"}, {"action": "wait", "seconds": 1.0}]}, lambda r: True)
        await check("GUI: type", "vm_type", {"text": text, "screenshot": False}, lambda r: True)
        await check("GUI: save", "vm_act", {"actions": [{"action": "key", "keys": "super+s"}, {"action": "wait", "seconds": 1.5},
                                                       {"action": "type", "text": "pmcp-gui-test", "submit": True}, {"action": "wait", "seconds": 1.5}]}, lambda r: True)
        await check("GUI: verify file", "vm_run", {"command": "f=$(ls ~/Documents/pmcp-gui-test.* 2>/dev/null | head -1); textutil -convert txt -stdout \"$f\"; rm -f \"$f\""},
                    lambda r: text in json.loads(r.content[0].text).get("stdout", ""))
        await check("GUI: quit TextEdit", "vm_key", {"keys": "super+q"}, lambda r: True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--vm", required=True, help="name or UUID of a running VM with Parallels Tools")
    parser.add_argument("--gui", action="store_true", help="also run the editor + save-dialog GUI flow")
    parser.add_argument("--manage", action="store_true", help="also test snapshots and port forwarding")
    parser.add_argument("--server-python", help="run the server with this Python instead of `uv run` (PYTHONPATH=this checkout)")
    sys.path.insert(0, str(REPO))
    sys.exit(asyncio.run(run(parser.parse_args())))


if __name__ == "__main__":
    main()
