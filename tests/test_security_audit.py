"""Regression tests for the November 2026 pre-launch security audit.

Each test fails on the behavior the audit found: a cmd working directory or
environment value that breaks out of quotes, a secret repeated in an error or
a log, a state directory left world-executable, or a secret write that follows
a symlink.
"""

from __future__ import annotations

import base64
import logging
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-audit-sec-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"

from parallels_mcp.audit import ActivityLog  # noqa: E402
from parallels_mcp.credentials import note_secret, remember  # noqa: E402
from urllib.parse import quote, quote_plus  # noqa: E402
from parallels_mcp.guest import ps_quote, shell_argv  # noqa: E402
from parallels_mcp.paths import state_dir, write_private  # noqa: E402
from parallels_mcp.policy import new_token  # noqa: E402
from parallels_mcp.prl import CommandResult, PrlCommandError  # noqa: E402



class CmdQuotingTests(unittest.TestCase):
    def test_cmd_cwd_and_env_cannot_break_out_of_the_command(self) -> None:
        cwd = 'C:\\temp" & whoami & "'
        env_value = "%PATH% & calc"
        argv = shell_argv("echo ok", family="windows", shell="cmd", cwd=cwd, env={"P": env_value})
        command = argv[-1]
        self.assertEqual(argv[0], "powershell.exe")
        self.assertIn(ps_quote(cwd), command)
        self.assertIn(ps_quote(env_value), command)
        self.assertIn("cmd.exe /d /v:off /s /c", command)
        self.assertIn(ps_quote("echo ok"), command)
        self.assertNotIn('cd /d "', command)
        self.assertNotIn('set "P=', command)

    def test_cmd_cwd_with_spaces_and_metacharacters_stays_a_literal(self) -> None:
        cwd = r"C:\Program Files\VM App"
        env_value = "bar baz"
        argv = shell_argv("echo ok", family="windows", shell="cmd", cwd=cwd, env={"FOO": env_value})
        command = argv[-1]
        self.assertEqual(argv[0], "powershell.exe")
        self.assertIn(ps_quote(cwd), command)
        self.assertIn(ps_quote(env_value), command)
        typographic = "C:\\temp\u2019 & whoami"
        argv = shell_argv("echo ok", family="windows", shell="cmd", cwd=typographic)
        self.assertIn(ps_quote(typographic), argv[-1])
        injected = r"C:\temp & echo pwned"
        argv = shell_argv("echo ok", family="windows", shell="cmd", cwd=injected)
        self.assertIn(ps_quote(injected), argv[-1])
        self.assertNotIn('cd /d "', argv[-1])

    def test_cmd_cwd_and_env_reject_line_breaks(self) -> None:
        with self.assertRaises(ValueError):
            shell_argv("echo ok", family="windows", shell="cmd", cwd="C:\\temp\nwhoami")
        with self.assertRaises(ValueError):
            shell_argv("echo ok", family="windows", shell="cmd", env={"P": "a\r\nb"})


class SecretRedactionTests(unittest.TestCase):
    def test_parallels_errors_do_not_repeat_a_remembered_secret(self) -> None:
        password = "Sup3rSecretPassw0rd!!"
        remember(password)
        result = CommandResult(
            args=("prlctl", "exec", "vm", "echo"),
            returncode=1,
            stdout="",
            stderr=f"sudo: {password}: authentication failed",
        )
        text = str(PrlCommandError(result))
        self.assertNotIn(password, text)
        self.assertIn("[redacted]", text)

    def test_the_activity_log_redacts_a_token_from_new_token(self) -> None:
        token = new_token()
        directory = Path(tempfile.mkdtemp(prefix="pmcp-activity-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        path = directory / "activity.jsonl"
        ActivityLog(path).record(
            source="inside",
            action="connect",
            summary="connect failed",
            ok=False,
            error=f"guest stderr included {token}",
        )
        text = path.read_text(encoding="utf-8")
        self.assertNotIn(token, text)
        self.assertIn("[redacted]", text)

    def test_tracebacks_redact_agent_tokens(self) -> None:
        token = new_token()
        log = logging.getLogger("parallels_mcp.security_audit")
        with self.assertLogs(log, level="ERROR") as captured:
            try:
                raise RuntimeError(f"Rejected token {token}")
            except RuntimeError:
                log.exception("Agent request failed")
        text = captured.output[0]
        self.assertNotIn(token, text)
        self.assertIn("Rejected token [redacted]", text)

    def test_a_url_encoded_secret_is_redacted(self) -> None:
        key = "TEST+VALUE/WITH=CHARS!"
        remember(key)
        encoded = quote(key, safe="")
        plus = quote_plus(key)
        text = str(PrlCommandError(CommandResult(
            args=("prlctl", "exec", "vm", "echo"),
            returncode=1,
            stdout="",
            stderr=f"rejected {encoded} and {plus}",
        )))
        self.assertNotIn(key, text)
        self.assertNotIn(encoded, text)
        self.assertNotIn(plus, text)
        self.assertIn("[redacted]", text)

    def test_base64_forms_of_a_remembered_secret_are_redacted(self) -> None:
        # 8 characters, and the standard and URL-safe encodings differ, with padding.
        secret = "key>>>>>"
        note_secret(secret)
        raw = secret.encode()
        standard = base64.b64encode(raw).decode("ascii")
        urlsafe = base64.urlsafe_b64encode(raw).decode("ascii")
        forms = (standard, standard.rstrip("="), urlsafe, urlsafe.rstrip("="))
        self.assertEqual(len(secret), 8)
        self.assertEqual(len(set(forms)), 4)
        self.assertTrue(standard.endswith("="))
        text = str(PrlCommandError(CommandResult(
            args=("prlctl", "exec", "vm", "echo"),
            returncode=1,
            stdout="",
            stderr=" ".join((secret, *forms)),
        )))
        self.assertNotIn(secret, text)
        for form in forms:
            self.assertNotIn(form, text)
        self.assertNotIn("[redacted]=", text)
        self.assertIn("[redacted]", text)


class StateFileTests(unittest.TestCase):
    def test_an_existing_world_readable_state_dir_is_tightened(self) -> None:
        home = Path(tempfile.mkdtemp(prefix="pmcp-state-mode-"))
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        target = home / "state"
        target.mkdir()
        target.chmod(0o755)
        with mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": str(target), "VMBRIDGE_HOME": ""}):
            chosen = state_dir()
        self.assertEqual(chosen, target)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode) & 0o077, 0)

    def test_write_private_does_not_follow_a_symlink_at_the_temp_name(self) -> None:
        home = Path(tempfile.mkdtemp(prefix="pmcp-write-private-"))
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        secret = home / "secret"
        secret.write_text("original", encoding="utf-8")
        target = home / "daemon.json"
        planted = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        planted.symlink_to(secret)
        write_private(target, "token-value")
        self.assertEqual(secret.read_text(encoding="utf-8"), "original")
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "token-value")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode) & 0o077, 0)
