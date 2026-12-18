"""Agent permission policy: defaults, persistence, tokens and the full ``check()`` matrix."""

import atexit
from contextlib import ExitStack
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, get_args
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-policy-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import policy as policy_mod  # noqa: E402
from parallels_mcp.policy import (  # noqa: E402
    IN_VM_CAPABILITIES,
    MAC,
    SELF_MANAGE_CAPABILITIES,
    USER,
    AgentControlError,
    Capability,
    Policy,
    PolicyFileError,
    PolicyStore,
    Scope,
    VmPolicy,
    new_token,
    policy_json,
    tokens_match,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
UUID_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
UUID_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
ALL_CAPABILITIES = set(get_args(Capability))
INSIDE_A = Scope("inside", vm_uuid=UUID_A)


class StoreTestCase(unittest.TestCase):
    """A policy store on a throwaway file, with PARALLELS_MCP_HOME pointing at a throwaway dir."""

    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="pmcp-test-policy-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": str(self.home), "PARALLELS_MCP_NO_ELICIT": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.path = self.home / "config.json"
        self.store = PolicyStore(self.path)

    def set_global(self, **changes) -> None:
        def mutate(policy: Policy) -> None:
            for key, value in changes.items():
                setattr(policy, key, value)

        self.store.update(mutate)


class DefaultsTests(StoreTestCase):
    def test_policy_defaults_are_agent_control_on_and_manage_all_off(self) -> None:
        policy = Policy()
        self.assertTrue(policy.default_agent_control)
        self.assertFalse(policy.manage_all_vms)
        self.assertFalse(policy.agents_paused)
        self.assertEqual(policy.daemon_port, 7865)
        self.assertEqual((policy.screenshot_max_width, policy.screenshot_max_height), (1280, 800))
        self.assertTrue(policy.show_menu_bar)
        self.assertTrue(policy.notify_on_agent_start)
        self.assertEqual(policy.auto_checkpoint_keep, 3)
        self.assertEqual(policy.vms, {})

    def test_vm_policy_defaults(self) -> None:
        entry = VmPolicy()
        self.assertIsNone(entry.agent_control, "None means: follow the global default")
        self.assertFalse(entry.paused)
        self.assertTrue(entry.admin_exec)
        self.assertFalse(entry.inside_agent)
        self.assertFalse(entry.inside_self_manage)
        self.assertFalse(entry.auto_checkpoint)
        self.assertIsNone(entry.token)
        self.assertIsNone(entry.signin_user)

    def test_missing_file_loads_defaults_and_creates_nothing(self) -> None:
        policy = self.store.load()
        self.assertEqual(policy, Policy())
        self.assertFalse(self.path.exists())

    def test_store_without_a_path_uses_the_state_directory(self) -> None:
        store = PolicyStore()
        self.assertEqual(store.path, self.home / "config.json")
        store.update(lambda p: setattr(p, "manage_all_vms", True))
        self.assertTrue((self.home / "config.json").is_file())
        self.assertTrue(PolicyStore().load().manage_all_vms)

    def test_agent_control_follows_the_global_default_unless_the_vm_overrides_it(self) -> None:
        policy = Policy(default_agent_control=False)
        self.assertFalse(policy.agent_control(UUID_A))
        policy.vms[UUID_A] = VmPolicy(agent_control=True)
        self.assertTrue(policy.agent_control(UUID_A))
        self.assertFalse(policy.agent_control(UUID_B))
        policy.default_agent_control = True
        policy.vms[UUID_B] = VmPolicy(agent_control=False)
        self.assertFalse(policy.agent_control(UUID_B))

    def test_uuid_lookup_ignores_braces_case_and_whitespace(self) -> None:
        policy = Policy(vms={UUID_A: VmPolicy(paused=True)})
        for spelling in (UUID_A.upper(), "{" + UUID_A + "}", "  {" + UUID_A.upper() + "}  "):
            with self.subTest(spelling=spelling):
                self.assertTrue(policy.vm(spelling).paused)

    def test_unknown_fields_are_ignored(self) -> None:
        policy = Policy.model_validate({"manage_all_vms": True, "from_the_future": 1, "vms": {UUID_A: {"paused": True, "x": 1}}})
        self.assertTrue(policy.manage_all_vms)
        self.assertTrue(policy.vms[UUID_A].paused)

    def test_scope_labels(self) -> None:
        self.assertEqual(MAC.label, "mac")
        self.assertEqual(USER.label, "user")
        self.assertEqual(Scope("inside", vm_uuid=UUID_A).label, f"inside:{UUID_A}")

    def test_new_tokens_are_prefixed_long_and_unique(self) -> None:
        tokens = {new_token() for _ in range(50)}
        self.assertEqual(len(tokens), 50)
        for token in tokens:
            self.assertTrue(token.startswith("pmcp_"))
            self.assertGreaterEqual(len(token), 40)

    def test_policy_json_hides_tokens_unless_asked(self) -> None:
        self.store.update_vm(UUID_A, inside_agent=True)
        self.store.update_vm(UUID_B, name="No token")
        policy = self.store.load()
        hidden = policy_json(policy)
        self.assertEqual(hidden["vms"][UUID_A]["token"], "set")
        self.assertIsNone(hidden["vms"][UUID_B]["token"])
        self.assertNotIn(policy.vms[UUID_A].token, json.dumps(hidden))
        shown = policy_json(policy, include_tokens=True)
        self.assertEqual(shown["vms"][UUID_A]["token"], policy.vms[UUID_A].token)


class PersistenceTests(StoreTestCase):
    def test_update_persists_and_a_new_store_instance_sees_it(self) -> None:
        returned = self.store.update(lambda p: setattr(p, "manage_all_vms", True))
        self.assertTrue(returned.manage_all_vms)
        self.assertTrue(PolicyStore(self.path).load().manage_all_vms)
        on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertIs(on_disk["manage_all_vms"], True)
        self.assertTrue(self.path.read_text(encoding="utf-8").endswith("\n"))

    def test_policy_file_is_private_to_the_user(self) -> None:
        self.store.update(lambda p: setattr(p, "agents_paused", True))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.store.update_vm(UUID_A, paused=True)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600, "still private after a second atomic replace")

    def test_an_existing_world_readable_file_becomes_private_when_rewritten(self) -> None:
        self.path.write_text("{}", encoding="utf-8")
        os.chmod(self.path, 0o644)
        self.store.update_vm(UUID_A, paused=True)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_lock_file_is_private_and_no_temp_files_are_left_behind(self) -> None:
        self.store.update_vm(UUID_A, paused=True)
        lock = self.path.with_suffix(".lock")
        self.assertTrue(lock.exists())
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)
        leftovers = sorted(p.name for p in self.home.iterdir() if p.name not in {"config.json", "config.lock"})
        self.assertEqual(leftovers, [])

    def test_update_does_not_mutate_the_policy_it_loaded_earlier(self) -> None:
        before = self.store.load()
        self.store.update(lambda p: setattr(p, "manage_all_vms", True))
        self.assertFalse(before.manage_all_vms)
        self.assertTrue(self.store.load().manage_all_vms)

    def test_a_failing_mutation_writes_nothing_and_releases_the_lock(self) -> None:
        self.store.update_vm(UUID_A, paused=True)
        snapshot = self.path.read_bytes()

        def boom(policy: Policy) -> None:
            policy.manage_all_vms = True
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            self.store.update(boom)
        self.assertEqual(self.path.read_bytes(), snapshot)
        self.store.update_vm(UUID_B, paused=True)  # would deadlock if the lock leaked
        self.assertIn(UUID_B, self.store.load().vms)

    def test_load_reloads_when_the_file_changes_underneath_it(self) -> None:
        self.store.update(lambda p: setattr(p, "manage_all_vms", True))
        self.assertTrue(self.store.load().manage_all_vms)
        other = PolicyStore(self.path)
        other.update(lambda p: setattr(p, "manage_all_vms", False))
        other.update_vm(UUID_A, paused=True)
        reloaded = self.store.load()
        self.assertFalse(reloaded.manage_all_vms)
        self.assertTrue(reloaded.vm(UUID_A).paused)

    def test_load_caches_while_the_file_is_unchanged(self) -> None:
        self.store.update_vm(UUID_A, paused=True)
        first = self.store.load()
        self.assertIs(self.store.load(), first)


class UpdateVmTests(StoreTestCase):
    def test_creates_an_entry_keyed_by_the_normalised_uuid(self) -> None:
        entry = self.store.update_vm("{" + UUID_A.upper() + "}", name="Ubuntu", paused=True)
        self.assertTrue(entry.paused)
        self.assertEqual(entry.name, "Ubuntu")
        self.assertEqual(list(self.store.load().vms), [UUID_A])

    def test_braced_and_plain_spellings_update_the_same_entry(self) -> None:
        self.store.update_vm("{" + UUID_A + "}", paused=True)
        self.store.update_vm(UUID_A.upper(), admin_exec=False)
        vms = self.store.load().vms
        self.assertEqual(list(vms), [UUID_A])
        self.assertTrue(vms[UUID_A].paused)
        self.assertFalse(vms[UUID_A].admin_exec)

    def test_changing_one_field_keeps_the_others(self) -> None:
        self.store.update_vm(UUID_A, name="Ubuntu", agent_control=False, auto_checkpoint=True)
        self.store.update_vm(UUID_A, paused=True)
        entry = self.store.load().vm(UUID_A)
        self.assertEqual(entry.name, "Ubuntu")
        self.assertIs(entry.agent_control, False)
        self.assertTrue(entry.auto_checkpoint)
        self.assertTrue(entry.paused)

    def test_other_vms_are_untouched(self) -> None:
        self.store.update_vm(UUID_A, paused=True)
        self.store.update_vm(UUID_B, admin_exec=False)
        self.assertTrue(self.store.load().vm(UUID_A).paused)
        self.assertTrue(self.store.load().vm(UUID_A).admin_exec)
        self.assertFalse(self.store.load().vm(UUID_B).paused)

    def test_an_empty_name_does_not_erase_the_stored_one(self) -> None:
        self.store.update_vm(UUID_A, name="Ubuntu")
        self.store.update_vm(UUID_A, name=None, paused=True)
        self.assertEqual(self.store.load().vm(UUID_A).name, "Ubuntu")

    def test_unknown_fields_are_rejected_and_listed_alphabetically(self) -> None:
        with self.assertRaises(ValueError) as caught:
            self.store.update_vm(UUID_A, zebra=1, apple=2, paused=True)
        self.assertIn("apple, zebra", str(caught.exception))
        self.assertFalse(self.path.exists(), "a rejected update must not write anything")

    def test_agent_control_can_be_set_back_to_follow_the_default(self) -> None:
        self.store.update_vm(UUID_A, agent_control=False)
        self.store.update_vm(UUID_A, agent_control=None)
        self.assertIsNone(self.store.load().vm(UUID_A).agent_control)


class TokenTests(StoreTestCase):
    def test_turning_inside_agent_on_issues_a_token(self) -> None:
        entry = self.store.update_vm(UUID_A, inside_agent=True)
        self.assertTrue(entry.token and entry.token.startswith("pmcp_"))
        self.assertEqual(self.store.load().vm(UUID_A).token, entry.token)

    def test_no_token_is_issued_while_inside_agent_is_off(self) -> None:
        entry = self.store.update_vm(UUID_A, name="Ubuntu", paused=True)
        self.assertIsNone(entry.token)

    def test_the_token_is_stable_across_later_updates(self) -> None:
        first = self.store.update_vm(UUID_A, inside_agent=True).token
        self.store.update_vm(UUID_A, paused=True)
        self.store.update_vm(UUID_A, inside_agent=True)
        self.assertEqual(self.store.load().vm(UUID_A).token, first)

    def test_vm_for_token_resolves_only_while_inside_agent_is_on(self) -> None:
        token = self.store.update_vm(UUID_A, inside_agent=True).token
        self.assertEqual(self.store.vm_for_token(token), UUID_A)
        self.store.update_vm(UUID_A, inside_agent=False)
        self.assertIsNone(self.store.vm_for_token(token), "a switched-off VM's token must stop working")
        self.assertEqual(self.store.load().vm(UUID_A).token, token, "but it is kept, so switching back on is seamless")
        self.store.update_vm(UUID_A, inside_agent=True)
        self.assertEqual(self.store.vm_for_token(token), UUID_A)

    def test_vm_for_token_rejects_empty_unknown_and_near_miss_tokens(self) -> None:
        token = self.store.update_vm(UUID_A, inside_agent=True).token
        for bad in ("", "pmcp_nope", token + "x", token[:-1], token.upper()):
            with self.subTest(token=bad):
                self.assertIsNone(self.store.vm_for_token(bad))

    def test_a_token_with_non_ascii_characters_is_simply_unknown(self) -> None:
        # Tokens are compared as bytes: secrets.compare_digest() used to raise TypeError for a non-ASCII token, turning a
        # malformed Authorization header into an exception instead of "no such token".
        self.store.update_vm(UUID_A, inside_agent=True)
        for bad in ("caf\u00e9", "\u65e5\u672c", "\xff", "pmcp_\u00e9", "\ud800"):
            with self.subTest(token=bad):
                self.assertIsNone(self.store.vm_for_token(bad))
        token = self.store.load().vm(UUID_A).token
        self.assertEqual(self.store.vm_for_token(token), UUID_A, "real tokens still work")

    def test_each_vm_resolves_only_its_own_token(self) -> None:
        token_a = self.store.update_vm(UUID_A, inside_agent=True).token
        token_b = self.store.update_vm(UUID_B, inside_agent=True).token
        self.assertNotEqual(token_a, token_b)
        self.assertEqual(self.store.vm_for_token(token_a), UUID_A)
        self.assertEqual(self.store.vm_for_token(token_b), UUID_B)

    def test_rotate_token_replaces_the_secret(self) -> None:
        old = self.store.update_vm(UUID_A, inside_agent=True).token
        new = self.store.rotate_token(UUID_A)
        self.assertNotEqual(new, old)
        self.assertTrue(new.startswith("pmcp_"))
        self.assertIsNone(self.store.vm_for_token(old))
        self.assertEqual(self.store.vm_for_token(new), UUID_A)
        self.assertEqual(self.store.load().vm(UUID_A).token, new)

    def test_rotating_while_inside_agent_is_off_does_not_enable_it(self) -> None:
        token = self.store.rotate_token(UUID_A)
        self.assertIsNone(self.store.vm_for_token(token))
        self.assertFalse(self.store.load().vm(UUID_A).inside_agent)

    def test_different_length_tokens_are_compared_at_equal_length(self) -> None:
        calls: list[tuple[int, int]] = []

        def spy(left: Any, right: Any) -> bool:
            calls.append((len(left), len(right)))
            return False

        with ExitStack() as stack:
            stack.enter_context(mock.patch("secrets.compare_digest", spy))
            try:
                stack.enter_context(mock.patch("parallels_mcp.policy.hmac.compare_digest", spy))
            except AttributeError:
                pass
            self.assertFalse(tokens_match("short-token", "a-much-longer-token-value"))
        self.assertTrue(calls, "the comparison has to run")
        self.assertTrue(all(left == right for left, right in calls), calls)

    def test_a_matching_token_does_not_skip_the_remaining_comparisons(self) -> None:
        first = self.store.update_vm(UUID_A, inside_agent=True).token
        second = self.store.update_vm(UUID_B, inside_agent=True).token
        third_id = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        third = self.store.update_vm(third_id, inside_agent=True).token
        seen: list[str | None] = []
        real = policy_mod.tokens_match

        def spy(given: str | None, expected: str | None) -> bool:
            seen.append(expected)
            return real(given, expected)

        with mock.patch.object(policy_mod, "tokens_match", spy):
            self.assertEqual(self.store.vm_for_token(first), UUID_A)
        self.assertEqual(seen, [first, second, third])


class CorruptFileTests(StoreTestCase):
    """An unreadable policy file fails closed: every agent is paused until it is repaired (the user is never blocked)."""

    def setUp(self) -> None:
        super().setUp()
        sleeper = mock.patch("parallels_mcp.policy.time.sleep")  # the retries between reads need not really wait
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def assert_locked_down(self) -> None:
        policy = self.store.load()
        self.assertTrue(policy.agents_paused)
        self.assertFalse(policy.default_agent_control)
        self.assertFalse(policy.manage_all_vms)
        self.assertEqual(policy.vms, {})
        for capability in sorted(ALL_CAPABILITIES):
            with self.assertRaises(AgentControlError, msg=capability):
                self.store.check(MAC, UUID_A, capability)
        with self.assertRaisesRegex(AgentControlError, "paused all agents"):
            self.store.check(MAC, UUID_A, "screen")
        self.store.check(USER, UUID_A, "manage")  # the human can still act, and fix the file

    def test_garbage_pauses_every_agent(self) -> None:
        for content in ("{not json", "", "[]", "null", '"text"', '{"manage_all_vms": "banana"}', '{"vms": 3}'):
            with self.subTest(content=content):
                self.path.write_text(content, encoding="utf-8")
                self.store = PolicyStore(self.path)
                self.assert_locked_down()

    def test_a_truncated_file_does_not_keep_the_part_that_parsed(self) -> None:
        self.path.write_text('{"manage_all_vms": true, "vms": {"' + UUID_A + '": {"paused": tr', encoding="utf-8")
        self.assert_locked_down()

    def test_one_invalid_field_rejects_the_whole_file_rather_than_guessing(self) -> None:
        self.path.write_text('{"manage_all_vms": true, "daemon_port": "abc"}', encoding="utf-8")
        self.assert_locked_down()

    def test_invalid_utf8_pauses_every_agent(self) -> None:
        self.path.write_bytes(b'{"manage_all_vms": true, "name": "\xff\xfe"}')
        self.assert_locked_down()

    def test_a_directory_in_place_of_the_file_pauses_every_agent(self) -> None:
        self.path.mkdir()
        self.assert_locked_down()

    def test_a_file_that_cannot_be_read_pauses_every_agent(self) -> None:
        self.store.update_vm(UUID_A, paused=False)
        os.chmod(self.path, 0)
        self.addCleanup(os.chmod, self.path, 0o600)
        if os.access(self.path, os.R_OK):
            self.skipTest("this user can read mode-000 files (root?)")
        self.store = PolicyStore(self.path)
        self.assert_locked_down()

    def test_a_folder_that_cannot_be_searched_pauses_every_agent(self) -> None:
        self.store.update_vm(UUID_A, paused=False)
        os.chmod(self.home, 0)
        self.addCleanup(os.chmod, self.home, 0o700)
        if os.access(self.path, os.R_OK):
            self.skipTest("this user can search mode-000 folders (root?)")
        self.store = PolicyStore(self.path)
        self.assert_locked_down()

    def test_a_missing_file_is_not_a_corrupt_one(self) -> None:
        policy = self.store.load()
        self.assertFalse(policy.agents_paused)
        self.assertTrue(policy.default_agent_control)

    def test_a_read_that_fails_once_is_retried(self) -> None:
        """A writer may be replacing the file just then; EMFILE and friends are transient."""

        self.store.update_vm(UUID_A, paused=True)
        store = PolicyStore(self.path)
        real_read = Path.read_text
        calls = {"n": 0}

        def flaky(self_path: Path, *args: Any, **kwargs: Any) -> str:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError(24, "Too many open files")
            return real_read(self_path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", flaky):
            policy = store.load()
        self.assertTrue(policy.vm(UUID_A).paused, "the real policy, not the lock-down")
        self.assertFalse(policy.agents_paused)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(self.sleep.call_count, 1)

    def test_three_failed_reads_give_up(self) -> None:
        self.path.write_text("{broken", encoding="utf-8")
        calls = {"n": 0}
        real_read = Path.read_text

        def counting(self_path: Path, *args: Any, **kwargs: Any) -> str:
            calls["n"] += 1
            return real_read(self_path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", counting):
            self.assertTrue(self.store.load().agents_paused)
        self.assertEqual(calls["n"], 3)

    def test_the_locked_down_state_is_never_cached(self) -> None:
        self.path.write_text("{broken", encoding="utf-8")
        self.assertTrue(self.store.load().agents_paused)
        self.path.write_text('{"manage_all_vms": true, "pad": "................"}', encoding="utf-8")
        policy = self.store.load()
        self.assertTrue(policy.manage_all_vms)
        self.assertFalse(policy.agents_paused)

    def test_a_repaired_file_unpauses_everything(self) -> None:
        self.path.write_text("{broken", encoding="utf-8")
        self.assert_locked_down()
        self.path.write_text("{}", encoding="utf-8")
        self.assertFalse(self.store.load().agents_paused)
        self.store.check(MAC, UUID_A, "screen")

    def test_inside_agent_tokens_stop_working_while_the_file_is_broken(self) -> None:
        token = self.store.update_vm(UUID_A, inside_agent=True).token
        self.assertEqual(self.store.vm_for_token(token), UUID_A)
        self.path.write_text("{broken", encoding="utf-8")
        self.assertIsNone(self.store.vm_for_token(token))

    def test_describe_reports_the_lock_down(self) -> None:
        self.path.write_text("{broken", encoding="utf-8")
        described = self.store.describe(UUID_A)
        self.assertTrue(described["paused"])
        self.assertFalse(described["agent_control"])

    def test_updates_refuse_to_overwrite_a_file_that_cannot_be_read(self) -> None:
        """Writing defaults back would erase pauses and inside-agent tokens."""

        self.path.write_text('{"agents_paused": true, "vms": {"x": {"token": "pmcp_secret"', encoding="utf-8")
        before = self.path.read_bytes()
        for change in (
            lambda: self.store.update_vm(UUID_A, paused=True),
            lambda: self.store.update(lambda p: setattr(p, "manage_all_vms", True)),
            lambda: self.store.rotate_token(UUID_A),
        ):
            with self.assertRaises(PolicyFileError) as caught:
                change()
            self.assertIn(str(self.path), str(caught.exception))
            self.assertIn("agents stay paused", str(caught.exception))
            self.assertIn("Removing it restores the defaults", str(caught.exception))
        self.assertEqual(self.path.read_bytes(), before, "the damaged file is left exactly as it was")

    def test_an_empty_file_also_blocks_updates(self) -> None:
        self.path.write_text("", encoding="utf-8")
        with self.assertRaises(PolicyFileError):
            self.store.update_vm(UUID_A, paused=True)

    def test_removing_the_file_restores_the_defaults_and_updates_work_again(self) -> None:
        self.path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(PolicyFileError):
            self.store.update_vm(UUID_A, paused=True)
        self.path.unlink()
        self.assertFalse(self.store.load().agents_paused)
        self.store.update_vm(UUID_A, paused=True)
        self.assertTrue(self.store.load().vm(UUID_A).paused)

    def test_a_failed_update_does_not_leave_the_lock_held(self) -> None:
        self.path.write_text("{broken", encoding="utf-8")
        for _ in range(3):
            with self.assertRaises(PolicyFileError):
                self.store.update_vm(UUID_A, paused=True)  # would deadlock on the second attempt if the lock leaked

    def test_the_policy_file_error_is_a_runtime_error(self) -> None:
        self.assertTrue(issubclass(PolicyFileError, RuntimeError))


class CheckUserScopeTests(StoreTestCase):
    def test_the_user_is_never_blocked(self) -> None:
        self.set_global(agents_paused=True, manage_all_vms=False, default_agent_control=False)
        self.store.update_vm(UUID_A, paused=True, agent_control=False, admin_exec=False)
        for capability in sorted(ALL_CAPABILITIES):
            for uuid in (UUID_A, UUID_B, "unknown-vm"):
                with self.subTest(capability=capability, uuid=uuid):
                    self.store.check(USER, uuid, capability)  # must not raise


class CheckTestCase(StoreTestCase):
    """Shared helper for the check() matrix (no tests of its own, so subclasses do not re-run each other)."""

    def blocked(self, uuid: str, capability: str, *needles: str, scope: Scope = MAC, vm_name: str | None = None) -> str:
        with self.assertRaises(AgentControlError) as caught:
            self.store.check(scope, uuid, capability, vm_name=vm_name)
        message = str(caught.exception)
        for needle in needles:
            self.assertIn(needle, message)
        return message


class CheckMacScopeTests(CheckTestCase):
    def test_the_capability_list_in_these_tests_is_exhaustive(self) -> None:
        self.assertEqual(ALL_CAPABILITIES, IN_VM_CAPABILITIES | SELF_MANAGE_CAPABILITIES | {"manage"})

    def test_defaults_allow_everything_except_managing_vms(self) -> None:
        for capability in sorted(ALL_CAPABILITIES - {"manage"}):
            with self.subTest(capability=capability):
                self.store.check(MAC, UUID_A, capability)
        self.blocked(UUID_A, "manage", "manage all VMs", "agent manage-all on")

    def test_manage_is_allowed_once_the_global_switch_is_on(self) -> None:
        self.set_global(manage_all_vms=True)
        self.store.check(MAC, UUID_A, "manage")
        self.store.check(MAC, UUID_B, "manage")

    def test_global_pause_blocks_every_capability_even_manage(self) -> None:
        self.set_global(agents_paused=True, manage_all_vms=True)
        for capability in sorted(ALL_CAPABILITIES):
            with self.subTest(capability=capability):
                self.blocked(UUID_A, capability, "paused all agents", "agent resume --all")

    def test_per_vm_pause_blocks_that_vm_only(self) -> None:
        self.set_global(manage_all_vms=True)
        self.store.update_vm(UUID_A, paused=True)
        for capability in sorted(ALL_CAPABILITIES):
            with self.subTest(capability=capability):
                self.blocked(UUID_A, capability, "taken back control", f"agent resume {UUID_A}")
                self.store.check(MAC, UUID_B, capability)

    def test_agent_control_off_blocks_everything_on_that_vm_only(self) -> None:
        self.store.update_vm(UUID_A, agent_control=False)
        for capability in sorted(ALL_CAPABILITIES - {"manage"}):
            with self.subTest(capability=capability):
                self.blocked(UUID_A, capability, "Agent control is turned off", f"agent set {UUID_A} --control on")
                self.store.check(MAC, UUID_B, capability)

    def test_manage_all_never_overrides_a_vm_with_agent_control_off(self) -> None:
        self.set_global(manage_all_vms=True)
        self.store.update_vm(UUID_A, agent_control=False)
        self.blocked(UUID_A, "manage", "Agent control is turned off", "clone, delete or reconfigure", f"agent set {UUID_A} --control on")
        self.store.check(MAC, UUID_B, "manage")

    def test_creating_a_new_vm_is_not_blocked_by_the_default_for_unconfigured_vms(self) -> None:
        from parallels_mcp.policy import NEW_VM

        self.set_global(manage_all_vms=True, default_agent_control=False)
        self.store.check(MAC, NEW_VM, "manage")
        self.blocked(UUID_A, "manage", "Agent control is turned off")

    def test_the_global_default_off_blocks_unconfigured_vms_but_not_explicitly_allowed_ones(self) -> None:
        self.set_global(default_agent_control=False)
        self.store.update_vm(UUID_B, agent_control=True)
        self.blocked(UUID_A, "exec", "Agent control is turned off")
        self.store.check(MAC, UUID_B, "exec")
        self.blocked("brand-new-vm", "screen", "Agent control is turned off")

    def test_admin_exec_off_blocks_only_the_admin_capability(self) -> None:
        self.store.update_vm(UUID_A, admin_exec=False)
        self.blocked(UUID_A, "admin", "Administrator commands are turned off", f"agent set {UUID_A} --admin on")
        for capability in sorted(ALL_CAPABILITIES - {"admin", "manage"}):
            with self.subTest(capability=capability):
                self.store.check(MAC, UUID_A, capability)
        self.store.check(MAC, UUID_B, "admin")

    def test_the_vm_name_is_used_in_messages_when_given(self) -> None:
        self.store.update_vm(UUID_A, agent_control=False)
        message = self.blocked(UUID_A, "screen", vm_name="Ubuntu Dev")
        self.assertIn("'Ubuntu Dev'", message)
        self.assertNotIn("'Ubuntu Dev'", self.blocked(UUID_A, "screen"), "without a name the uuid is used")

    def test_uuid_spellings_do_not_matter(self) -> None:
        self.store.update_vm(UUID_A, agent_control=False)
        for spelling in (UUID_A.upper(), "{" + UUID_A + "}"):
            with self.subTest(spelling=spelling):
                self.blocked(spelling, "screen", "Agent control is turned off")

    def test_agent_control_error_is_a_permission_error(self) -> None:
        self.assertTrue(issubclass(AgentControlError, PermissionError))

    def test_check_sees_changes_made_by_other_processes_immediately(self) -> None:
        self.store.check(MAC, UUID_A, "screen")
        PolicyStore(self.path).update_vm(UUID_A, agent_control=False)
        self.blocked(UUID_A, "screen", "Agent control is turned off")
        PolicyStore(self.path).update_vm(UUID_A, agent_control=True)
        self.store.check(MAC, UUID_A, "screen")


class CheckInsideScopeTests(CheckTestCase):
    """The agent-inside-the-VM matrix."""

    def enable(self, **changes) -> None:
        self.store.update_vm(UUID_A, inside_agent=True, **changes)

    def test_blocked_while_agent_inside_the_vm_is_off(self) -> None:
        for capability in sorted(ALL_CAPABILITIES):
            with self.subTest(capability=capability):
                self.blocked(UUID_A, capability, "'Agent Inside the VM' is turned off", f"agent set {UUID_A} --inside-agent on", scope=INSIDE_A)

    def test_in_vm_capabilities_are_allowed_on_its_own_vm_once_enabled(self) -> None:
        self.enable()
        for capability in sorted(IN_VM_CAPABILITIES):
            with self.subTest(capability=capability):
                self.store.check(INSIDE_A, UUID_A, capability)

    def test_never_allowed_to_act_on_another_vm(self) -> None:
        self.enable()
        self.store.update_vm(UUID_B, inside_agent=True)
        self.set_global(manage_all_vms=True)
        for capability in sorted(ALL_CAPABILITIES):
            with self.subTest(capability=capability):
                message = self.blocked(UUID_B, capability, "only act on its own VM", UUID_A, scope=INSIDE_A)
                self.assertNotIn("turned off", message)

    def test_manage_is_never_allowed_even_with_every_switch_on(self) -> None:
        self.enable(inside_self_manage=True)
        self.set_global(manage_all_vms=True)
        self.blocked(UUID_A, "manage", "cannot create, delete or reconfigure", scope=INSIDE_A)

    def test_power_and_snapshots_need_inside_self_manage(self) -> None:
        self.enable()
        for capability in sorted(SELF_MANAGE_CAPABILITIES):
            with self.subTest(capability=capability):
                self.blocked(UUID_A, capability, "may not snapshot, revert or restart", f"agent set {UUID_A} --inside-self-manage on", scope=INSIDE_A)
        self.store.update_vm(UUID_A, inside_self_manage=True)
        for capability in sorted(SELF_MANAGE_CAPABILITIES):
            with self.subTest(allowed=capability):
                self.store.check(INSIDE_A, UUID_A, capability)

    def test_a_mac_agent_needs_no_inside_self_manage_for_power_or_snapshots(self) -> None:
        for capability in sorted(SELF_MANAGE_CAPABILITIES):
            self.store.check(MAC, UUID_A, capability)

    def test_pauses_apply_to_inside_agents_too(self) -> None:
        self.enable()
        self.store.update_vm(UUID_A, paused=True)
        self.blocked(UUID_A, "exec", "taken back control", scope=INSIDE_A)
        self.store.update_vm(UUID_A, paused=False)
        self.store.check(INSIDE_A, UUID_A, "exec")
        self.set_global(agents_paused=True)
        self.blocked(UUID_A, "exec", "paused all agents", scope=INSIDE_A)

    def test_agent_control_off_and_admin_off_apply_to_inside_agents_too(self) -> None:
        self.enable(admin_exec=False)
        self.blocked(UUID_A, "admin", "Administrator commands are turned off", scope=INSIDE_A)
        self.store.check(INSIDE_A, UUID_A, "exec")
        self.store.update_vm(UUID_A, agent_control=False)
        self.blocked(UUID_A, "exec", "Agent control is turned off", scope=INSIDE_A)

    def test_scope_uuid_spelling_does_not_matter(self) -> None:
        self.enable()
        self.store.check(Scope("inside", vm_uuid="{" + UUID_A.upper() + "}"), UUID_A, "screen")
        self.store.check(INSIDE_A, "{" + UUID_A.upper() + "}", "screen")

    def test_a_scope_without_a_vm_can_act_on_nothing(self) -> None:
        self.enable()
        self.blocked(UUID_A, "screen", "only act on its own VM", scope=Scope("inside"))

    def test_the_wrong_vm_is_reported_before_any_other_problem(self) -> None:
        self.set_global(agents_paused=True)
        self.blocked(UUID_B, "exec", "only act on its own VM", scope=INSIDE_A)


class DescribeTests(StoreTestCase):
    def test_describe_reports_effective_settings(self) -> None:
        self.assertEqual(
            self.store.describe(UUID_A),
            {
                "agent_control": True,
                "paused": False,
                "admin_exec": True,
                "inside_agent": False,
                "inside_self_manage": False,
                "auto_checkpoint": False,
                "confirm_destructive": False,
                "manage_all_vms": False,
                "signin_user": None,
            },
        )

    def test_describe_folds_the_global_pause_and_default_into_the_vm(self) -> None:
        self.set_global(agents_paused=True, default_agent_control=False, manage_all_vms=True)
        self.store.update_vm(UUID_A, signin_user="dev", auto_checkpoint=True)
        described = self.store.describe(UUID_A)
        self.assertTrue(described["paused"])
        self.assertFalse(described["agent_control"])
        self.assertTrue(described["manage_all_vms"])
        self.assertEqual(described["signin_user"], "dev")
        self.assertTrue(described["auto_checkpoint"])


class ConcurrencyTests(StoreTestCase):
    def run_threads(self, count: int, target) -> None:
        barrier = threading.Barrier(count)
        errors: list[BaseException] = []

        def worker(index: int) -> None:
            try:
                barrier.wait(timeout=10)
                target(index)
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertFalse([t for t in threads if t.is_alive()], "a worker is stuck: the lock was not released")
        self.assertEqual(errors, [])

    def test_concurrent_update_vm_from_threads_loses_nothing(self) -> None:
        uuids = [f"{i:08d}-0000-0000-0000-000000000000" for i in range(16)]

        def work(index: int) -> None:
            self.store.update_vm(uuids[index], name=f"vm-{index}", paused=True)

        self.run_threads(len(uuids), work)
        vms = self.store.load().vms
        self.assertEqual(sorted(vms), sorted(uuids))
        self.assertTrue(all(entry.paused for entry in vms.values()))
        self.assertEqual({entry.name for entry in vms.values()}, {f"vm-{i}" for i in range(16)})

    def test_separate_store_objects_on_one_file_also_lose_nothing(self) -> None:
        uuids = [f"{i:08d}-1111-1111-1111-111111111111" for i in range(12)]

        def work(index: int) -> None:
            PolicyStore(self.path).update_vm(uuids[index], admin_exec=False)

        self.run_threads(len(uuids), work)
        self.assertEqual(sorted(self.store.load().vms), sorted(uuids))

    def test_concurrent_read_modify_write_increments_are_all_counted(self) -> None:
        start = self.store.load().daemon_port
        per_thread, workers = 10, 8

        def work(index: int) -> None:
            for _ in range(per_thread):
                self.store.update(lambda p: setattr(p, "daemon_port", p.daemon_port + 1))

        self.run_threads(workers, work)
        self.assertEqual(self.store.load().daemon_port, start + per_thread * workers)

    def test_concurrent_updates_to_one_vm_keep_every_field(self) -> None:
        changes = [
            {"paused": True},
            {"admin_exec": False},
            {"auto_checkpoint": True},
            {"inside_self_manage": True},
            {"signin_user": "dev"},
            {"agent_control": False},
        ]

        def work(index: int) -> None:
            self.store.update_vm(UUID_A, **changes[index])

        self.run_threads(len(changes), work)
        entry = self.store.load().vm(UUID_A)
        self.assertTrue(entry.paused)
        self.assertFalse(entry.admin_exec)
        self.assertTrue(entry.auto_checkpoint)
        self.assertTrue(entry.inside_self_manage)
        self.assertEqual(entry.signin_user, "dev")
        self.assertIs(entry.agent_control, False)

    def test_concurrent_inside_agent_enables_issue_one_token_each(self) -> None:
        uuids = [f"{i:08d}-2222-2222-2222-222222222222" for i in range(8)]

        def work(index: int) -> None:
            self.store.update_vm(uuids[index], inside_agent=True)

        self.run_threads(len(uuids), work)
        tokens = [self.store.load().vm(uuid).token for uuid in uuids]
        self.assertEqual(len(set(tokens)), len(uuids))
        for uuid, token in zip(uuids, tokens):
            self.assertEqual(self.store.vm_for_token(token), uuid)

    def test_concurrent_updates_from_separate_processes_lose_nothing(self) -> None:
        """The policy file is shared by the MCP servers, the CLI, the daemon and the app: the lock must hold across processes."""

        child = (
            "import sys\n"
            "from pathlib import Path\n"
            "from parallels_mcp.policy import PolicyStore\n"
            "store = PolicyStore(Path(sys.argv[1]))\n"
            "worker, rounds = int(sys.argv[2]), int(sys.argv[3])\n"
            "for i in range(rounds):\n"
            "    store.update(lambda p: setattr(p, 'daemon_port', p.daemon_port + 1))\n"
            "    store.update_vm(f'{worker:08d}-0000-0000-0000-{i:012d}', name=f'w{worker}-{i}', paused=True)\n"
        )
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PARALLELS_MCP_HOME": str(self.home)}
        workers, rounds = 4, 5
        processes = [
            subprocess.Popen(
                [sys.executable, "-c", child, str(self.path), str(n), str(rounds)],
                env=env,
                cwd=str(REPO_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for n in range(workers)
        ]
        for process in processes:
            _, stderr = process.communicate(timeout=120)
            self.assertEqual(process.returncode, 0, stderr)
        policy = self.store.load()
        self.assertEqual(policy.daemon_port, 7865 + workers * rounds)
        self.assertEqual(len(policy.vms), workers * rounds)


if __name__ == "__main__":
    unittest.main()
