"""Price one repair at the first review without spending or advancing the run."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from unittest import TestCase
from unittest.mock import patch

from agent_runtime import project_checks
from agent_runtime.io import canonical
from agent_runtime.project_capacity import capacity
from agent_runtime.project_context import reserve_request
from agent_runtime.project_forecast import print_remaining_forecast, progress_estimate, remaining_roles, status_forecast
from agent_runtime.project_review_plan import plan
from agent_runtime.token_budget import admission_estimate
import test_project_autonomous as delivery


class RepairForecast(TestCase):
    def setUp(self):
        suite = delivery.AutonomousDelivery()
        self.addCleanup(suite.doCleanups)
        suite.setUp()
        self.engine = suite.runtime.engine
        self.policy, self.state, self.task = suite.policy, suite.runtime.state, suite.task
        self.policy["project_workflow"]["coordinated_review"] = "v1"
        self.task.update(phase="reviewer", repairs=0)
        self.state["model_calls"] = 12
        # Observations from 367e before the second reviewer request.
        self.budget = dict(remaining=105186, calibrated_overhead=10000, by_role={
            "developer": dict(reserved=2, charged=60729),
            "tester": dict(reserved=2, charged=74180),
            "reviewer": dict(reserved=1, charged=38847)})
        self.roles = [("reviewer", 40055), ("architect_accept", 25000)]

    def route(self):
        return plan(self.state, self.budget, self.roles, current=True)

    def test_trial_367e_uses_three_alternatives_and_only_one_final_acceptance(self):
        before = deepcopy((self.state, self.budget))
        ledger = self.engine.store.token_budget.path
        data = ledger.read_bytes()
        route = self.route()
        # One current request and acceptance at the prior reviewer rate.
        self.assertEqual(route.delivery, 40055 + 38847)
        self.assertEqual(route.repair.tokens, route.delivery + 30365 + 37090 + 40055)
        self.assertEqual(route.repair.headroom, -81226)
        self.assertEqual(route.mixed.tokens, route.repair.tokens + 38847)
        self.assertEqual(route.coordinated, route.mixed.tokens - 30365)
        self.assertEqual((route.repair.calls, route.mixed.calls, route.calls), (5, 6, 5))
        progress = progress_estimate(self.state, self.budget)
        self.assertIn("with production repair ~183996 (5 calls)", progress)
        self.assertNotIn("joint review", progress)
        self.assertIn("joint review and production repair", str(status_forecast(self.state, self.budget)))
        self.assertEqual(before, (self.state, self.budget))
        self.assertEqual(data, ledger.read_bytes())

    def test_supplement_cannot_be_priced_below_frozen_suite_and_calibrated_overhead(self):
        self.budget["by_role"]["tester"] = dict(reserved=2, not_dispatched=1, charged=1000)
        self.budget["calibrated_overhead"] = 16000
        self.task["frozen_tests"]["edits"][0]["content"] = "# frozen line\n" * 5100
        route = self.route()

        def floor(production):
            projected = deepcopy(self.state)
            project_checks.request_extension(self.policy, projected["task"], "", ["AC-1"])
            if production:
                projected["task"]["supplement"]["unfixed_head"] = self.task["head"]
            envelope = reserve_request(projected, "tester")
            return admission_estimate(len(canonical(envelope)), 16000, 2000)

        self.assertEqual(route.coordinated, route.delivery + 38847 + 40055 + floor(False))
        self.assertEqual(route.repair.tokens, route.delivery + 30365 + 40055 + floor(True))
        self.assertGreater(floor(True), floor(False))
        self.assertNotIn("supplement", self.task)

    def test_role_caps_non_dispatches_and_exact_remaining_tokens(self):
        self.budget["by_role"].update(developer=dict(reserved=3, not_dispatched=1, charged=60729),
                                    architect_accept=dict(reserved=1, not_dispatched=1, charged=0, remaining=38847))
        self.policy["limits"]["tokens"]["limits"]["architect_accept"] = 38847
        self.budget["remaining"] = 186412
        route = self.route()
        self.assertEqual((route.repair.headroom, route.repair.short_roles), (0, ()))
        self.assertEqual(route.mixed.short_roles, ("architect_accept",))
        self.assertEqual(route.short_roles, route.mixed.short_roles)
        self.assertEqual(route.mixed.headroom, -38847)
        # A narrow request must not discount the full review on a changed candidate.
        self.roles[0] = ("reviewer", 16000)
        self.assertEqual(self.route().repair.tokens, 16000 + 38847 + 30365 + 37090 + 38847)

    def test_explicit_replacement_preserves_prior_charge_and_prices_only_one_new_request(self):
        self.state.update(pending=dict(kind="model"), status="BLOCKED_POLICY")
        self.budget.update(charged=344814, limit=450000)
        self.budget["by_role"]["reviewer"]["unknown"] = 1
        self.assertEqual(progress_estimate(self.state, self.budget), "")
        self.assertEqual(status_forecast(self.state, self.budget), [])
        before = deepcopy(self.budget)
        with redirect_stdout(StringIO()) as out:
            print_remaining_forecast(self.state, self.budget, 25000)
        self.assertIn("one pass ~63847", out.getvalue())
        self.assertIn("including charges so far 344814", out.getvalue())
        self.assertEqual(self.budget, before)

    def test_blind_opinion_counts_its_return_once_before_the_counter_is_committed(self):
        findings = [dict(kind="testing", severity="medium", description="Invalid evidence")]
        review = dict(summary="PRIVATE", findings=findings, acceptance_evidence=[])
        self.task.update(phase="architect_accept", coverage_review=dict(review=review))
        for production in (False, True):
            if production:
                findings.append(dict(kind="correctness", severity="medium", description="Invalid nested field"))
            roles = remaining_roles(self.state)
            self.assertEqual(roles.count("developer"), int(production))
            self.assertEqual(roles.count("tester"), 1)
            self.assertEqual(roles.count("architect_accept"), 2)
            costs = [(role, 25000) for role in roles]
            room = capacity(self.state, self.budget, costs)
            self.assertEqual((room.extra_calls, room.extra_tokens, room.protected_tokens), (0, 0, 0))
            estimate = progress_estimate(self.state, self.budget)
            self.assertIn("one pass ~" + str(38847 * 3 + 37090 + 30365 * production), estimate)
            self.assertNotIn("joint review", estimate)
            self.assertNotIn("PRIVATE", estimate)

    def test_unavailable_routes_do_not_appear_as_recoverable(self):
        with patch.dict(self.task, repairs=2):
            self.assertIsNone(self.route().repair)
            self.assertGreater(self.route().coordinated, 0)
        with patch.dict(self.task, test_repairs=2):
            self.assertIsNotNone(self.route().repair)
            self.assertEqual(self.route().coordinated, 0)
        with patch.dict(self.policy["project_workflow"], architect_consultation=None):
            self.assertIsNone(self.route().mixed)
            self.assertIsNotNone(self.route().repair)
        with patch.dict(self.policy, test_paths=self.policy["test_paths"][:1]):
            self.assertIsNone(self.route().repair)
            self.assertIsNone(self.route().mixed)
            self.assertEqual(self.route().coordinated, 0)
