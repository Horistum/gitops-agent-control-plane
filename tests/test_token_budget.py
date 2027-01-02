"""Offline admission, recovery and accounting tests with no provider transport."""
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_runtime.io import Closed, NotDispatched, Unavailable, canonical, digest
from agent_runtime.reasoning import provider_request
from agent_runtime.store import Store
from agent_runtime.token_budget import BudgetExceeded, TokenBudget


class TokenBudgetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "run" / "tokens.json"

    def budget(self, **changes):
        settings = dict(total=100, limits={"audit": 30}, overhead=2, output_reserve=5, scope="run-a")
        return TokenBudget(self.path, **{**settings, **changes})

    def test_exact_boundaries_and_separate_limits(self):
        budget = self.budget()
        self.assertEqual(budget.estimate("x" * 69), 30)
        self.assertTrue(budget.reserve("a", "audit", "x" * 69))
        with self.assertRaises(BudgetExceeded) as rejected:
            budget.reserve("b", "audit", "x")
        self.assertEqual(rejected.exception.details["scope"], "role")
        self.assertTrue(budget.reserve("c", "tester", "x" * 189))
        self.assertEqual(budget.report()["remaining"], 0)
        with self.assertRaises(BudgetExceeded) as rejected:
            budget.reserve("d", "developer", "x")
        self.assertEqual(rejected.exception.details["scope"], "run")
        self.assertEqual(budget.report()["reserved"], 2)

    def test_proportional_serialized_input_and_private_content(self):
        request = {"instructions": "do not log this", "payload": "ü" * 22}
        budget = self.budget()
        estimate = budget.estimate(request, output_reserve=13)
        self.assertEqual(budget.estimate(canonical(request), output_reserve=13), estimate)
        self.assertGreater(estimate, budget.estimate(request["payload"], output_reserve=13))
        budget.reserve("id", "developer", request, output_reserve=13)
        self.assertEqual(budget.report()["charged"], estimate)
        self.assertNotIn("do not log this", self.path.read_text())
        self.assertNotIn("ü", self.path.read_text())

    def test_restart_unknown_dispatch_and_idempotent_reconciliation(self):
        budget = self.budget()
        budget.reserve("first", "audit", "abc")
        resumed = self.budget(require_existing=True)
        self.assertTrue(resumed.pending("first"))
        self.assertFalse(resumed.reserve("first", "audit", b"abc"))
        for role, payload, output in [("audit", "abd", 5), ("audit", "abc", 6), ("other", "abc", 5)]:
            with self.assertRaises(Closed):
                resumed.reserve("first", role, payload, output_reserve=output)
        resumed.reserve("retry", "audit", "abc")
        self.assertEqual(resumed.report()["unknown"], 2)
        usage = {"input_tokens": 8, "cached_input_tokens": 8, "output_tokens": 2}
        self.assertTrue(resumed.record("retry", usage))
        self.assertTrue(budget.recorded("retry"))
        self.assertFalse(budget.record("retry", usage))
        self.assertFalse(budget.reserve("retry", "audit", "abc"))
        report = budget.report()
        self.assertEqual(report["calibrated_overhead"], 7)
        self.assertEqual(report["estimated_tokens"], 13)  # Pending call after calibration
        self.assertEqual(report["charged"], 23)  # Cached input is already included
        self.assertEqual(report["unknown"], 1)
        self.assertEqual(report["recorded"], 1)
        self.assertEqual(budget.estimate("abc"), 13)
        with self.assertRaises(BudgetExceeded):
            budget.reserve("third", "audit", "abc")
        with self.assertRaises(Closed):
            resumed.record("retry", {"input_tokens": 1})
        with self.assertRaises(Closed):
            resumed.release("retry")
        budget.record("first", {"input_tokens": 0, "output_tokens": 0})
        self.assertEqual(budget.report()["charged"], 10)
        self.assertEqual(budget.estimate("abc"), 13)

    def test_missing_counter_vs_explicit_zero(self):
        budget = self.budget()
        for key, usage in enumerate([None, {}, {"input_tokens": 0}, {"output_tokens": 0},
                                     {"input_tokens": 0, "output_tokens": 0}]):
            budget.reserve(str(key), "tester", b"abc")
            budget.record(str(key), usage)
        report = budget.report()
        self.assertEqual(report["token_observations"],
                         {"input_tokens": 2, "output_tokens": 2, "cached_input_tokens": 0})
        self.assertEqual(report["calls_without_usage"], 2)
        self.assertEqual(report["charged"], 8 + 8 + 5 + 3 + 0)
        self.assertEqual(report["unknown"], 0)

    def test_not_dispatched_restores_capacity_without_double_spending(self):
        budget = self.budget(total=8)
        budget.reserve("a", "audit", b"abc")
        self.assertTrue(budget.release("a"))
        self.assertFalse(budget.release("a"))
        self.assertEqual(budget.report()["not_dispatched"], 1)
        self.assertEqual(budget.report()["charged"], 0)
        with self.assertRaises(Closed):
            budget.record("a", {})
        self.assertTrue(budget.reserve("a", "audit", b"abc"))
        self.assertEqual(budget.report()["reserved"], 1)
        self.assertEqual(budget.report()["not_dispatched"], 0)
        self.assertEqual(budget.report()["charged"], 8)

    def test_overrun_keeps_receipt_and_blocks_only_affected_scope(self):
        budget = self.budget()
        budget.reserve("first", "audit", "x")
        budget.record("first", {"input_tokens": 3, "output_tokens": 45})
        self.assertEqual(budget.report()["by_role"]["audit"]["overrun"], 18)
        with self.assertRaises(BudgetExceeded):
            budget.reserve("second", "audit", "x")
        self.assertTrue(budget.reserve("second", "tester", "x"))
        budget.record("second", {"input_tokens": 4, "output_tokens": 60})
        report = self.budget(require_existing=True).report()
        self.assertEqual(report["remaining"], 0)
        self.assertEqual(report["overrun"], 12)
        self.assertEqual(report["recorded"], 2)
        with self.assertRaises(BudgetExceeded):
            budget.reserve("third", "reviewer", "x")

    def test_reattachment_rechecks_overrun_without_double_charging(self):
        budget = self.budget(total=16)
        budget.reserve("first", "audit", "x")
        budget.reserve("second", "tester", "x")
        self.assertFalse(budget.check("first", "audit", "x"))
        budget.record("second", {"input_tokens": 3, "output_tokens": 6})
        with self.assertRaises(BudgetExceeded):
            budget.check("first", "audit", "x")
        self.assertTrue(budget.pending("first"))
        self.assertEqual(budget.report()["charged"], 17)

    def test_malformed_usage_cannot_free_a_reservation(self):
        budget = self.budget()
        budget.reserve("id", "audit", "x")
        original = self.path.read_bytes()
        for usage in ({"input_tokens": True}, {"other": 1}, {"cached_input_tokens": 1},
                      {"input_tokens": 0, "cached_input_tokens": 1}, {"output_tokens": -1}, []):
            with self.subTest(usage=usage), self.assertRaises(Closed):
                budget.record("id", usage)
        self.assertEqual(original, self.path.read_bytes())
        with self.assertRaises(Closed):
            budget.record("missing", {})

    def test_policy_identity_limits_and_lost_ledger(self):
        with self.assertRaises(Closed):
            self.budget(require_existing=True)
        for settings in (dict(total=True), dict(overhead=-1), dict(output_reserve=0),
                         dict(limits={"tester": 0.1}), dict(limits={"": 1})):
            with self.subTest(config=settings), self.assertRaises(Closed):
                self.budget(**settings)
        self.assertFalse(self.path.exists())
        budget = self.budget()
        for settings in (dict(scope="run-b"), dict(limits={}), dict(total=101), dict(overhead=1)):
            with self.subTest(config=settings), self.assertRaises(Closed):
                self.budget(**settings)
        self.path.unlink()
        with self.assertRaises(Closed):
            budget.reserve("missing", "audit", "x")
        self.path.symlink_to(self.path.with_name("absent"))
        with self.assertRaises(Closed):
            self.budget()

    def test_damaged_and_structurally_invalid_records_fail_closed(self):
        budget = self.budget()
        budget.reserve("id", "audit", "abc")
        state = json.loads(self.path.read_bytes())
        state["entries"].clear()
        self.path.write_bytes(canonical(state))
        with self.assertRaises(Closed):
            budget.report()
        state.pop("checksum")
        state["entries"]["id"] = None
        state["checksum"] = digest(canonical(state))
        self.path.write_bytes(canonical(state))
        with self.assertRaises(Closed):
            self.budget()

    def test_write_failures_preserve_previous_snapshot(self):
        budget = self.budget()
        with patch("agent_runtime.token_budget.atomic_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                budget.reserve("key", "audit", "x")
        self.assertEqual(budget.report()["reserved"], 0)
        budget.reserve("key", "audit", "x")
        with patch("agent_runtime.token_budget.atomic_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                budget.record("key", {"input_tokens": 0, "output_tokens": 0})
        self.assertTrue(self.budget().pending("key"))

    def test_generated_ledger_conserves_reservations_across_restarts(self):
        rand = random.Random(72)
        for i in range(40):
            budget = self.budget(limits={}, total=1_000_000)
            role = rand.choice(["developer", "tester", "reviewer"])
            key = str(i)
            budget.reserve(key, role, b"x" * rand.randrange(80))
            outcome = rand.randrange(5)
            if outcome == 0:
                budget.release(key)
            elif outcome > 1:
                usage = {"input_tokens": rand.randrange(90)}
                if outcome >= 3:
                    usage["output_tokens"] = rand.randrange(40)
                if outcome == 4:
                    usage["cached_input_tokens"] = usage["input_tokens"]
                budget.record(key, usage)
            result = budget.report()
            groups = result["by_role"].values()
            self.assertEqual(result["reserved"], i + 1)
            for name in ("reserved", "recorded", "unknown", "not_dispatched",
                         "charged", "input_tokens", "output_tokens", "estimated_tokens"):
                self.assertEqual(result[name], sum(g[name] for g in groups))
            self.assertEqual(result["charged"], result["input_tokens"] + result["output_tokens"]
                             + result["estimated_tokens"])
            self.assertEqual(result["reserved"], result["recorded"] + result["unknown"]
                             + result["not_dispatched"])


class StoreAdmissionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.budget = TokenBudget(self.root / "tokens.json", 500, {"audit_a": 200, "audit_b": 0},
                                  output_reserve=10)
        self.store = Store(self.root, {"run_id": "run", "effect_epoch": 1, "model_calls": 0,
                                     "policy_hash": "policy", "runtime_hash": "runtime",
                                     "policy": {"limits": {"model_calls": 3}}, "pending": None})
        self.store.token_budget = self.budget
        self.store.save()
        self.payload = {"phase": "audit_a"}
        self.output = {"usage": {"input_tokens": 25, "cached_input_tokens": 7, "output_tokens": 8}}
        self.perform = Mock(return_value=self.output)
        self.builder = self.enterContext(patch("agent_runtime.reasoning.provider_request",
            side_effect=lambda payload: {"instructions": "i", "input": payload, "output_schema": {}}))

    def restore(self):
        self.store = Store(self.root)
        self.store.token_budget = self.budget

    def test_limit_rejection_and_failed_preparation_do_not_consume_calls(self):
        prepare = Mock(side_effect=Closed("offline"))
        with self.assertRaises(BudgetExceeded):
            self.store.effect("model", {"phase": "audit_b"}, self.perform, prepare=prepare)
        prepare.assert_not_called()
        with self.assertRaisesRegex(Closed, "offline"):
            self.store.effect("model", self.payload, self.perform, prepare=prepare)
        self.perform.assert_not_called()
        self.assertIsNone(self.store.state["pending"])
        self.assertEqual(self.store.state["model_calls"], 0)
        self.assertEqual(self.budget.report()["reserved"], 0)
        self.store.effect("verify", {}, self.perform)
        self.assertEqual(self.budget.report()["reserved"], 0)

    def test_controller_role_includes_schema_instructions_and_effect_id(self):
        self.builder.side_effect = provider_request
        payload = {"phase": "discovery", "sources": {}}
        self.store.token_budget = TokenBudget(self.root / "delivery.json", 100_000, {})
        self.perform.return_value = {"protocol_error": "invalid output"}
        self.store.effect("model", payload, self.perform)
        request = provider_request({**payload, "effect_id": self.store.last_effect_id})
        self.assertTrue(request["instructions"])
        self.assertTrue(request["output_schema"])
        expected = self.store.token_budget.estimate(request)
        row = self.store.token_budget.report()["by_role"]["discovery"]
        self.assertEqual((row["charged"], row["estimated_tokens"], row["calls_without_usage"]),
                         (expected, expected, 1))

    def test_reserve_full_request_before_dispatch_and_replay_after_failure(self):
        def verify_reservation(identity):
            self.builder.assert_called_once_with({**self.payload, "effect_id": identity})
            request = self.builder.side_effect(self.builder.call_args.args[0])
            self.assertEqual(self.budget.report()["charged"], self.budget.estimate(request))
            self.assertTrue(self.budget.pending(identity))
            self.assertEqual(Store(self.root).state["pending"]["dispatch_state"], "dispatched")
            return self.output

        self.perform.side_effect = verify_reservation
        self.store.after_receipt = Mock(side_effect=InterruptedError)
        with self.assertRaises(InterruptedError):
            self.store.effect("model", self.payload, self.perform)
        self.assertEqual(self.budget.report()["unknown"], 1)
        prepare = Mock()
        for _ in range(2):
            self.restore()
            self.assertEqual(self.store.effect("model", self.payload, self.perform, prepare=prepare), self.output)
            self.assertEqual(self.budget.report()["charged"], 33)
            self.assertEqual(self.budget.report()["recorded"], 1)
            self.store.save()
        self.perform.assert_called_once()
        prepare.assert_not_called()
        self.builder.assert_called_once()

    def test_crash_after_admission_before_dispatch_resumes_same_intent(self):
        save = self.store.save

        def stop_before_dispatch(**options):
            if self.store.state["pending"]["dispatch_state"] == "dispatched":
                raise InterruptedError
            save(**options)

        with patch.object(self.store, "save", side_effect=stop_before_dispatch), self.assertRaises(InterruptedError):
            self.store.effect("model", self.payload, self.perform)
        self.perform.assert_not_called()
        self.restore()
        self.assertEqual(self.store.state["pending"]["dispatch_state"], "not_started")
        self.assertTrue(self.budget.pending(self.store.state["pending"]["id"]))
        self.store.effect("model", self.payload, self.perform)
        self.perform.assert_called_once()
        self.assertEqual(self.budget.report()["reserved"], 1)
        self.assertEqual(self.store.state["model_calls"], 1)

    def test_not_dispatched_proof_releases_and_retry_reserves_again(self):
        with self.assertRaises(NotDispatched):
            self.store.effect("model", self.payload, Mock(side_effect=NotDispatched))
        self.assertEqual(self.budget.report()["charged"], 0)
        self.assertEqual(self.budget.report()["not_dispatched"], 1)
        self.restore()
        self.store.effect("model", self.payload, self.perform)
        self.assertEqual(self.budget.report()["charged"], 33)
        self.assertEqual(self.budget.report()["not_dispatched"], 0)
        self.assertEqual(self.store.state["model_calls"], 1)

    def test_unknown_stays_charged_until_explicit_worker_recovery(self):
        self.perform.side_effect = Unavailable("timeout")
        with self.assertRaises(Unavailable):
            self.store.effect("model", self.payload, self.perform)
        self.restore()
        with self.assertRaises(Closed) as hold:
            self.store.effect("model", self.payload, self.perform)
        self.assertEqual(hold.exception.code, "MODEL_OUTCOME_UNKNOWN")
        self.assertGreater(self.budget.report()["charged"], 0)
        key = self.store.state["pending"]["id"]
        self.assertTrue(self.budget.pending(key))
        worker = Mock(return_value=self.output)
        self.store.recover_model_receipt(key, worker)
        self.assertEqual(self.budget.report()["charged"], 33)
        self.assertTrue(self.budget.recorded(key))
        self.store.recover_model_receipt(key, worker)
        worker.assert_called_once_with({**self.payload, "effect_id": key})
        self.store.effect("model", self.payload, self.perform)
        self.perform.assert_called_once()
        self.assertEqual(self.budget.report()["reserved"], 1)

    def test_no_reattachment_without_the_unstarted_intent(self):
        stale = Store(self.root)
        stale.token_budget = self.budget
        with self.assertRaises(Unavailable):
            self.store.effect("model", self.payload, Mock(side_effect=Unavailable))
        with self.assertRaisesRegex(Closed, "unstarted intent"):
            stale.effect("model", self.payload, self.perform)
        self.perform.assert_not_called()
        self.assertEqual(self.budget.report()["unknown"], 1)

    def test_invalid_usage_never_releases_or_repeats_a_dispatch(self):
        self.perform.return_value = {"usage": None}
        for _ in range(2):
            self.restore()
            with self.assertRaisesRegex(Closed, "usage"):
                self.store.effect("model", self.payload, self.perform)
        self.perform.assert_called_once()
        self.assertGreater(self.budget.report()["charged"], 0)
        self.assertEqual(self.budget.report()["unknown"], 1)

    def test_explicit_new_epoch_keeps_unresolved_call_charged(self):
        with self.assertRaises(Unavailable):
            self.store.effect("model", self.payload, Mock(side_effect=Unavailable))
        before = self.budget.report()["charged"]
        state = self.store.state
        state["abandoned_effects"] = [state["pending"]]
        state.update(pending=None, effect_epoch=2)
        self.store.save()
        self.store.effect("model", self.payload, self.perform)
        report = self.budget.report()
        self.assertEqual((report["reserved"], report["unknown"], report["recorded"]), (2, 1, 1))
        self.assertEqual(report["charged"], before + 33)

    def test_post_call_overrun_blocks_new_dispatch_but_allows_replay(self):
        large = {"usage": {"input_tokens": 80, "output_tokens": 500}}
        self.perform.return_value = large
        self.store.effect("model", self.payload, self.perform)
        self.store.save()
        self.restore()
        self.assertEqual(self.budget.report()["overrun"], 80)
        self.assertEqual(self.store.effect("model", self.payload, self.perform), large)
        with self.assertRaises(BudgetExceeded):
            self.store.effect("model", {"phase": "developer"}, self.perform)
        self.perform.assert_called_once()
        self.assertEqual(self.store.state["model_calls"], 1)
