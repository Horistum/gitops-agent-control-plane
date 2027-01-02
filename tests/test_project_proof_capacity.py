"""Protect coordinated test repairs without reserving or granting model work."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from unittest import TestCase
from unittest.mock import patch

from agent_runtime.contracts import response_schema
from agent_runtime.project_capacity import capacity
from agent_runtime.project_checks import request_extension
from agent_runtime.project_context import downstream_roles, reserve_request
from agent_runtime.project_forecast import print_remaining_forecast, progress_estimate, remaining_roles, status_forecast
import test_project_autonomous as delivery


class ProofCapacity(TestCase):
    def setUp(self):
        suite = delivery.AutonomousDelivery()
        self.addCleanup(suite.doCleanups)
        suite.setUp()
        self.trial = suite.runtime
        self.policy, self.state, self.task = suite.policy, suite.runtime.state, suite.task
        self.policy["project_workflow"]["coordinated_review"] = "v1"
        self.task.update(phase="reviewer", test_repairs=2, consultations=[
            dict(role="architect_accept", head="1"*40, causes=["previous"])])
        self.edits = self.task["frozen_tests"]["edits"]
        for path in self.policy["test_paths"][1:3]:
            self.edits.append(dict(path=path, content="# frozen supplement\n" * 50))
        # Replay f266 immediately before the final review sequence. Two
        # independent test repairs have been charged and a new head exists.
        self.state.update(model_calls=15)
        self.roles = [("reviewer", 34318), ("architect_accept", 25000)]
        self.budget = dict(remaining=133736, charged=416264, limit=550000, calibrated_overhead=10000,
                           by_role={"reviewer": dict(reserved=3, charged=112419),
                                    "tester": dict(reserved=3, charged=105681),
                                    "architect_accept": dict(reserved=1, charged=31439),
                                    "chief_plan": dict(reserved=1, charged=9849)})

    def room(self):
        return capacity(self.state, self.budget, self.roles)

    def test_f266_unfunded_transfer_never_buys_a_repeat_or_suppresses_the_actual_review(self):
        before = deepcopy((self.state, self.budget))
        ledger = self.trial.ledger
        saved = ledger.path.read_bytes()
        room = self.room()
        plan = room.proof_plan
        self.assertEqual((plan.calls, plan.short_calls, room.optional_calls), (6, 1, 0))
        self.assertGreater(plan.short_tokens, 0)
        self.assertEqual(plan.tokens - plan.short_tokens, self.budget["remaining"])
        self.assertGreater(room.optional_tokens, self.roles[0][1])
        with patch.object(ledger, "report", return_value=self.budget):
            payload = self.trial.view("reviewer")
        self.assertEqual(payload["retrieval"]["context_followups_remaining"], 0)
        verdicts = response_schema(payload)["properties"]["verdict"]["enum"]
        self.assertNotIn("need_context", verdicts)
        for option in ("blocked", "ready", "fix", "replan"):
            self.assertIn(option, verdicts)
        pending = dict(kind="model", request=dict(payload=payload))
        with patch.dict(self.state, pending=pending, model_calls=20), patch.object(
                ledger, "report", side_effect=AssertionError("repriced a pending request")):
            self.assertEqual(self.trial.view("reviewer"), payload)
        self.assertEqual(before, (self.state, self.budget))
        self.assertEqual(saved, ledger.path.read_bytes())

    def test_exact_transfer_boundary_counts_fresh_acceptance_and_larger_measured_charges(self):
        self.state.update(model_calls=14)
        # The undelivered chief request contributes no call to the measured mean.
        balances = self.budget["by_role"]
        balances["chief_plan"].update(reserved=2, not_dispatched=1, charged=26000)
        expected = 34318 + 31439 + 26000 + 35227 + 37473 + 31439
        self.budget["remaining"] = expected
        room = self.room()
        self.assertEqual((room.proof_plan.tokens, room.proof_plan.short_tokens), (expected, 0))
        self.assertEqual((room.protected_calls, room.optional_calls, room.optional_tokens), (4, 0, 0))
        self.assertEqual(room.protected_tokens, expected - 34318 - 31439)
        self.budget["remaining"] -= 1
        self.assertEqual(self.room().proof_plan.short_tokens, 1)
        self.budget["remaining"] += 200000
        # A ceiling on acceptance must pay both the current acceptance
        # and a new one after changing the tests.
        caps = self.policy["limits"]["tokens"]["limits"]
        caps["architect_accept"] = balances["architect_accept"]["remaining"] = 2 * 31439 - 1
        self.assertEqual(self.room().proof_plan.short_roles, ("architect_accept",))
        balances["architect_accept"]["remaining"] += 1
        self.assertEqual(self.room().proof_plan.short_roles, ())
        balances["architect_accept"].update(reserved=1, not_dispatched=1, charged=0)
        self.assertEqual(self.room().proof_plan.tokens, expected + 2 * (37473 - 31439))

    def test_ordinary_final_repair_and_chief_transfer_are_not_double_charged(self):
        self.task.update(test_repairs=1)
        self.edits.pop()
        self.state.update(model_calls=11)
        self.budget.update(remaining=450000)
        room = self.room()
        self.assertEqual((room.proof_plan.calls, room.protected_calls, room.optional_calls), (9, 7, 0))
        self.state.update(model_calls=15)
        room = self.room()
        self.assertEqual(room.proof_plan.short_calls, 4)
        self.assertEqual((room.protected_calls, room.optional_calls), (3, 0))
        self.assertGreaterEqual(room.protected_tokens, 35227 + 37473 + 31439)
        # Once the tester is active, only the possible exchange is extra.
        self.task.update(test_repairs=2, phase="tester")
        request_extension(self.policy, self.task, "PRIVATE", ["AC-1"])
        self.roles.insert(0, ("tester", 35227))
        self.state.update(model_calls=13)
        self.assertEqual((self.room().proof_plan.calls, self.room().protected_calls), (7, 4))
        with patch.dict(self.policy, test_paths=self.policy["test_paths"][:3]):
            self.assertIsNone(self.room().proof_plan)

    def test_last_test_path_still_protects_the_tester_and_both_new_opinions(self):
        self.task.update(phase="architect_accept", repairs=1)
        self.roles = self.roles[-1:]
        self.policy["limits"]["repairs"] = 3
        self.state["model_calls"] = self.policy["limits"]["model_calls"] - 4
        self.budget.update(remaining=400000, charged=50000, limit=450000)
        self.edits.append(dict(path=self.policy["test_paths"][3], content="# supplement\n"))
        self.assertEqual(len(self.policy["test_paths"]) - len(self.edits), 1)
        before = deepcopy(self.state)
        room = self.room()
        self.assertIsNone(room.proof_plan)  # No spare module for an exchange.
        self.assertEqual((room.protected_calls, room.optional_calls), (3, 0))
        with patch.object(self.trial.ledger, "report", return_value=self.budget):
            payload = self.trial.view("architect_accept")
        self.assertEqual(payload["retrieval"]["context_followups_remaining"], 0)
        self.assertEqual(self.state, before)
        with patch.dict(self.policy["project_workflow"], architect_consultation=None):
            self.assertEqual(self.room().protected_calls, 3)
        with patch.dict(self.task):
            self.task.pop("test_repairs")
            self.assertEqual(self.room().protected_calls, 3)
            self.assertIsNone(self.room().proof_plan)
        with patch.dict(self.policy, test_paths=self.policy["test_paths"][:-1]):
            self.assertEqual(self.room().protected_calls, 0)

    def test_eligibility_limits_and_call_only_ledger(self):
        for changes in (dict(proof_reserve_used=True), dict(repairs=2), dict(merge_sha="x"),
                        dict(revision_hunks=["pinned"]), dict(test_repairs=0),
                        dict(consultations=[dict(role=r) for r, _ in self.roles])):
            with self.subTest(changes=changes), patch.dict(self.task, changes):
                self.assertIsNone(self.room().proof_plan)
        for flag in ("coordinated_review", "autonomous_repair", "architect_consultation"):
            with self.subTest(flag=flag), patch.dict(self.policy["project_workflow"], {flag: None}):
                self.assertIsNone(self.room().proof_plan)
        self.state.update(model_calls=14)
        with patch.dict(self.policy["limits"]):
            self.policy["limits"].pop("tokens")
            room = capacity(self.state, None, [(role, 0) for role, _ in self.roles])
            self.assertIsNone(room.optional_tokens)
            self.assertEqual((room.protected_calls, room.optional_calls), (4, 0))
        self.state.update(model_calls=5)
        self.budget["remaining"] = 500000
        self.assertGreater(self.room().optional_calls, 0)

    def test_higher_risk_preserves_all_fresh_reviews_and_forecasts_never_grant_a_transfer(self):
        self.task.update(phase="architect_accept")
        self.roles = self.roles[-1:]
        self.state.update(model_calls=18)
        plan = self.room().proof_plan
        self.assertEqual((plan.calls, plan.short_calls), (5, 3))
        with patch.dict(self.task, risk="high"), patch.dict(self.policy, risk_ceiling="high"), \
                patch.dict(self.state["goal"], risk_ceiling="high"), patch.dict(self.state, model_calls=16):
            roles = downstream_roles(self.state, "tester")
            self.assertGreater(len(roles), 2)
            prices = [(role, self.trial.ledger.estimate(reserve_request(self.state, role)))
                      for role in remaining_roles(self.state)]
            plan = capacity(self.state, self.budget, prices).proof_plan
            self.assertEqual((plan.calls, plan.short_calls), (7, 3))
            with redirect_stdout(StringIO()) as high:
                print_remaining_forecast(self.state, self.budget, None)
            for text in (progress_estimate(self.state, self.budget), str(status_forecast(self.state, self.budget)),
                         high.getvalue()):
                self.assertIn("with chief test transfer and fresh reviews", text)
                self.assertIn(f"({plan.calls} calls)", text)
                self.assertIn("short 3 calls", text)
                self.assertNotIn("joint review", text)
        before = deepcopy(self.state)
        with redirect_stdout(StringIO()) as out:
            print_remaining_forecast(self.state, self.budget, None)
        for text in (progress_estimate(self.state, self.budget), str(status_forecast(self.state, self.budget)),
                     out.getvalue()):
            self.assertIn("with chief test transfer and fresh reviews", text)
            self.assertIn("5 calls)", text)
            self.assertIn("short 3 calls", text)
        self.assertEqual(self.state, before)
        self.assertNotIn("proof_reserve_used", self.task)
