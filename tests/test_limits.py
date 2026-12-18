"""Foreground time budget and how a returned result is judged."""

import unittest

from parallels_mcp.limits import FOREGROUND_LIMIT_S, foreground_timeout, outcome_error, outcome_ok


class ForegroundTimeoutTests(unittest.TestCase):
    def test_a_request_past_the_client_limit_is_clamped_and_explained(self) -> None:
        capped, note = foreground_timeout(300)
        self.assertEqual(capped, FOREGROUND_LIMIT_S)
        self.assertIn("50", note or "")
        self.assertIn("300", note or "")

    def test_a_short_request_is_left_alone(self) -> None:
        self.assertEqual(foreground_timeout(10), (10.0, None))
        self.assertEqual(foreground_timeout(0.2, floor=1), (1.0, None))


class OutcomeTests(unittest.TestCase):
    def test_ok_comes_from_the_result_not_from_the_call_returning(self) -> None:
        self.assertTrue(outcome_ok(None))
        self.assertTrue(outcome_ok({"stdout": "hi"}))
        self.assertFalse(outcome_ok({"ok": False, "returncode": 0}))
        self.assertFalse(outcome_ok({"returncode": 2}))
        self.assertTrue(outcome_ok({"returncode": 0}))
        self.assertEqual(outcome_error({"returncode": 3, "stderr": "no such file"}), "no such file")
        self.assertEqual(outcome_error({"returncode": 3}), "exit 3")
        self.assertIsNone(outcome_error({"ok": True}))
