"""Direct Codex replacement review against disposable Git. No live provider."""
from contextlib import redirect_stdout
from io import StringIO
import shutil
import unittest
from unittest.mock import patch

from agent_runtime.actions import action
from agent_runtime.codex_limits import recheck_delay
from agent_runtime.cooldown import COOLDOWN_FILE
from agent_runtime.io import Closed, NotDispatched, atomic_json, locked
from agent_runtime.service import RunService
from agent_runtime.store import Store
from agent_runtime.terminal_review import decide
from agent_runtime.token_budget import TOKEN_FILE
import test_project_cli


def observation(allowed=True, *, used=10, reset=120, reached=None):
    return {"status": "available", "ordinary_usage_allowed": allowed, "reached": reached,
            "windows": [{"name": "primary", "used_percent": used, "window_minutes": 300, "resets_at": reset}]}


class ObservationDelayTests(unittest.TestCase):
    def test_only_a_nearby_full_window_after_explicit_restriction_can_schedule_a_check(self):
        for limits in (observation(True, used=100), observation(None, used=100),
                       observation(False, used=99), observation(False, used=100, reset=100),
                       observation(False, used=100, reset=None), observation(False, used=100, reset=401),
                       {"status": "timeout"}):
            self.assertIsNone(recheck_delay(limits, 100))
        denied = observation(True, used=100, reached="rate_limit_reached")
        denied["windows"].append(dict(denied["windows"][0], name="secondary", resets_at=110))
        self.assertEqual(recheck_delay(denied, 100.25), 10)


@unittest.skipUnless(shutil.which("git"), "Project setup requires Git")
class ProviderRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_project_cli.ProjectTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.invoke = self.fixture.invoke

    def blocked(self, *settings, **kwargs):
        self.root = self.fixture.blocked_codex(*settings, **kwargs)
        atomic_json(self.root / COOLDOWN_FILE, {"retry_at": 0, "strikes": 1})
        self.before = self.checkpoint()
        self.send = self.enterContext(patch("agent_runtime.reasoning.run"))
        self.addCleanup(self.send.assert_not_called)
        self.query = self.enterContext(patch("agent_runtime.terminal_review.read_limits"))
        self.sleep = self.enterContext(patch("agent_runtime.terminal_review.time.sleep"))
        self.enterContext(patch("agent_runtime.terminal_review.time.time", return_value=100))

    def checkpoint(self):
        return [(self.root / name).read_bytes() for name in ("state.json", TOKEN_FILE, COOLDOWN_FILE)]

    def test_proven_failed_spawn_never_offers_a_replacement_or_checks_the_account(self):
        self.fixture.isolated_test_peer()
        self.invoke(*self.fixture.setup, "--tokens", "320000")
        _, head, policy, goal, _ = self.fixture.project.inputs("Return two")
        engine = self.fixture.project.start(policy, goal, head)
        with patch.object(engine.reasoning, "execute", side_effect=NotDispatched("spawn")):
            self.assertEqual(engine.tick()["status"], "WAITING_EXTERNAL")
        with patch("agent_runtime.terminal_review.read_limits") as query:
            text = self.invoke("status")
            self.assertIn("Not dispatched. The same reservation", text)
            self.assertNotIn("retry --wait", text)
            self.invoke("retry", "--wait", answer="retry-effect", expected=2)
            query.assert_not_called()
        usage = RunService(engine.root).usage()
        self.assertEqual((usage["not_dispatched"], usage["unknown_outcomes"]), (1, 0))
        self.assertEqual(usage["token_budget"]["charged"], 0)

    def test_offline_preview_and_allowed_account_never_establish_a_failed_turn_outcome(self):
        self.blocked()
        status = self.invoke("status")
        self.assertIn("Outcome unknown", status)
        self.assertIn("retry --wait", status)
        self.assertIn("Estimated replacement", self.invoke("retry"))
        self.query.assert_not_called()
        self.query.return_value = observation(True)
        text = self.invoke("retry", "--wait", answer="yes")
        self.assertIn("individual request still receives HTTP 429", text)
        self.assertIn("No action taken", text)
        self.assertNotIn("PRIVATE_CLI", text)
        self.query.assert_called_once()
        self.sleep.assert_not_called()
        self.assertEqual(self.checkpoint(), self.before)

    def test_one_reset_recheck_asks_for_exact_consent_and_keeps_unknown_charged(self):
        self.blocked()
        self.query.side_effect = [observation(False, used=100), observation(True)]

        def unlocked(seconds):
            with locked(self.root):
                self.assertEqual(seconds, 20)
                self.assertEqual(self.checkpoint(), self.before)

        self.sleep.side_effect = unlocked
        usage = RunService(self.root).usage()
        text = self.invoke("retry", "--wait", answer="retry-effect")
        self.assertIn("Recorded retry-effect", text)
        self.sleep.assert_called_once_with(20)
        self.assertEqual(self.query.call_count, 2)
        after = RunService(self.root).usage()
        self.assertEqual(after["token_budget"], usage["token_budget"])
        self.assertTrue(after["uncertain_calls"][0]["abandoned"])
        self.assertEqual(after["reserved_calls"], 1)

    def test_explicit_restriction_is_never_cleared_by_an_inconclusive_recheck(self):
        self.blocked()
        denied = observation(False, used=100)
        for last in (denied, observation(None), {"status": "timeout"}, {"status": "login_required"}):
            with self.subTest(last=last), redirect_stdout(StringIO()), patch("builtins.input") as ask:
                self.query.side_effect = [denied, last]
                with self.assertRaises(Closed):
                    decide(self.root, "retry", wait=True)
                ask.assert_not_called()
                self.assertEqual(self.checkpoint(), self.before)
        self.assertEqual(self.sleep.call_count, 4)
        self.assertEqual(self.query.call_count, 8)

    def test_no_wait_or_prompt_for_long_or_unrelated_windows(self):
        self.blocked()
        for limits in (observation(False, used=100, reset=70000), observation(False),
                       observation(True, reached="workspace_member_credits_depleted")):
            self.query.return_value = limits
            text = self.invoke("retry", "--wait", answer="retry-effect", expected=2)
            self.assertIn("account restriction", text)
            self.assertEqual(self.checkpoint(), self.before)
        self.sleep.assert_not_called()

    def test_combined_wait_is_bounded_even_when_an_account_reset_is_close(self):
        self.blocked()
        self.query.return_value = observation(False, used=100)
        with patch("agent_runtime.cooldown.Cooldown.active", side_effect=[
                {"retry_after": 3600}, None, None]):
            self.assertIn("account restriction", self.invoke("retry", "--wait", answer="retry-effect", expected=2))
        self.sleep.assert_called_once_with(3600)
        self.query.assert_called_once()
        self.assertEqual(self.checkpoint(), self.before)

    def test_unavailable_first_observation_is_a_warning_and_never_grants_consent(self):
        self.blocked()
        self.query.return_value = {"status": "timeout"}
        text = self.invoke("retry", "--wait")
        self.assertIn("Account availability unknown", text)
        self.assertIn("No action taken", text)
        self.assertEqual(self.checkpoint(), self.before)

    def test_receipt_appears_during_account_check_and_blocks_replacement(self):
        self.blocked()
        pending = Store(self.root).state["pending"]
        receipt = self.root / "receipts" / (pending["id"] + ".json")

        def arrive(_):
            atomic_json(receipt, {})
            return observation(True)

        self.query.side_effect = arrive
        text = self.invoke("retry", "--wait", answer="retry-effect", expected=2)
        self.assertIn("receipt arrived", text)
        self.assertIn("Consume the original receipt", self.invoke("retry", "--wait", answer="retry-effect"))
        self.query.assert_called_once()
        self.assertEqual(self.checkpoint(), self.before)

    def test_account_observation_drops_writer_lock_and_detects_concurrent_pause(self):
        self.blocked()

        def pause(_):
            action(self.root, "pause")
            return observation(True)

        self.query.side_effect = pause
        self.assertIn("Decision changed", self.invoke("retry", "--wait", answer="retry-effect", expected=2))
        self.assertIsNotNone(Store(self.root).state["pending"])
        self.assertTrue(Store(self.root).state["paused"])

    def test_role_shortfall_precedes_account_read_and_keeps_the_pending_effect(self):
        self.blocked("--role-tokens", "discovery=24000")
        self.assertIn("role limit", self.invoke("retry", "--wait", answer="retry-effect", expected=2))
        self.query.assert_not_called()
        self.sleep.assert_not_called()
        self.assertEqual(self.checkpoint(), self.before)

    def test_inadequate_lifetime_call_count_stops_before_account_read(self):
        self.blocked("--model-calls", "7")
        self.assertIn("remaining route", self.invoke("retry", "--wait", answer="retry-effect", expected=2))
        self.query.assert_not_called()
        self.assertEqual(self.checkpoint(), self.before)

    def test_run_shortfall_does_not_replace_or_increase_the_unknown_charge(self):
        # Enough for initial dispatch and the later roles, or for the
        # replacement in isolation. Counting all three exceeds this limit.
        self.blocked(tokens="105000")
        self.assertIn("run limit", self.invoke("retry", "--wait", answer="retry-effect", expected=2))
        self.assertEqual(self.checkpoint(), self.before)
        self.assertIn("may stop before dispatch", self.invoke("retry"))
        self.assertEqual(self.checkpoint(), self.before)
        self.query.assert_not_called()
