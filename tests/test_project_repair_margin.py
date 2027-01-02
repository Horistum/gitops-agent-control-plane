"""Protect an affordable source correction before the first implementation lands."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from agent_runtime.project_checks import request_extension
from agent_runtime.project_forecast import progress_estimate, status_forecast
from agent_runtime.project_review_plan import lookup_decision, plan
import test_project_review_plan as plans


class ProductionMargin(TestCase):
    def setUp(self):
        suite = self.suite = plans.ReviewPlanning()
        self.addCleanup(suite.doCleanups)
        suite.setUp()
        self.policy, self.state, self.task = suite.policy, suite.state, suite.task
        self.task.update(phase="developer", edit_regions=dict(head=self.task["base"], spans=[]),
                         head=self.task["base"], working_set=["app.py"])
        self.view = dict(suite.payload, phase="developer")
        # Run 6e11 at the second implementation turn. The fixture models
        # complete scheduled reads. An incomplete search retains its allowance.
        self.state["model_calls"] = 6
        self.budget = suite.budget
        self.budget.update(remaining=321235)
        self.budget["by_role"]["developer"] = dict(reserved=1, charged=18197)
        self.roles = [("developer", 30562), ("tester", 16678), ("reviewer", 15373), ("architect_accept", 15382)]

    def route(self):
        return plan(self.state, self.budget, self.roles, current=True, source_bytes=81500)

    def limit(self):
        return lookup_decision(self.state, self.budget, self.roles, self.view, self.suite.previous)[0]

    def test_scheduled_repeat_cannot_consume_the_only_affordable_developer_retry(self):
        before = deepcopy((self.state, self.budget))
        path = self.suite.runtime.ledger.path
        contents = path.read_bytes()
        report = self.route()
        self.assertGreaterEqual(report.lookup_tokens, self.roles[0][1])
        self.assertEqual(report.mixed.tokens, report.coordinated + 18197)
        self.assertEqual(report.evidence_retry.tokens, report.mixed.tokens + 18197)
        self.assertEqual((report.calls, report.mixed.calls, report.evidence_retry.calls,
                          report.chief_retry.calls), (7, 8, 9, 10))
        self.assertGreater(report.evidence_retry.headroom, 0)
        self.assertLess(report.chief_retry.headroom, 0)
        self.assertEqual(self.limit(), 0)
        self.assertEqual((self.state, self.budget), before)
        self.assertEqual(path.read_bytes(), contents)

    def test_chief_and_direct_paths_share_the_same_delivery_and_obey_all_limits(self):
        balances = self.budget["by_role"]
        balances["chief_plan"] = dict(reserved=2, not_dispatched=1, charged=25000)
        report = self.route()
        self.assertEqual(report.chief_retry.tokens, report.evidence_retry.tokens + 25000)
        self.budget["remaining"] = report.chief_retry.tokens + self.roles[0][1] - 1
        self.assertEqual(self.limit(), 0)
        self.budget["remaining"] += 1
        self.assertEqual(self.limit(), 1)
        self.budget["remaining"] = 700000
        with patch.dict(self.policy["limits"], model_calls=16):
            self.assertEqual(self.limit(), 0)
        with patch.dict(self.policy["limits"], model_calls=15):
            self.assertEqual(self.limit(), 0)
        caps = self.policy["limits"]["tokens"]["limits"]
        caps.update(chief_plan=24999, developer=2 * 30562 + 2 * 18197 - 1)
        for key in caps:
            balances[key]["remaining"] = caps[key]
        self.assertEqual(self.route().chief_retry.short_roles, ("chief_plan",))
        self.assertEqual(self.limit(), 0)
        balances["developer"]["remaining"] += 1
        self.assertEqual(self.limit(), 1)

    def test_initial_incomplete_and_unresolved_requests_keep_normal_investigation(self):
        self.assertEqual(lookup_decision(self.state, self.budget, self.roles, self.view, {}), (None, "initial"))
        for changes in (dict(requested_files=["missing.py"]), dict(context_activity=[
                dict(kind="need_context", searches=1)]), dict(risk="high"), dict(critical=True)):
            with self.subTest(changes=changes), patch.dict(self.task, changes):
                self.assertIsNone(self.limit())
        with patch.dict(self.task, edit_regions=None):
            self.assertIsNone(self.route().repair)
            self.assertEqual(self.limit(), 1)
        with patch.dict(self.policy["reasoning"], worker={}):
            self.assertIsNone(self.route().chief_retry)
        with patch.dict(self.policy["project_workflow"], architect_consultation=None):
            self.assertIsNone(self.route().evidence_retry)
        with patch.dict(self.task, consultations=[dict(role="developer", head=self.task["head"])]):
            self.assertIsNone(self.route().evidence_retry)
            self.assertIsNone(self.route().chief_retry)

    def test_active_repair_quotes_only_one_developer_return_even_on_last_test_slot(self):
        self.state["model_calls"] = 11
        self.task.update(frozen_tests=self.suite.frozen, repairs=1, feedback=[
            dict(phase="architect_accept", kind="coverage", repair_counter="repairs",
                 repair_target="developer", head=self.task["head"])])
        self.policy["test_paths"] = self.policy["test_paths"][:2]
        request_extension(self.policy, self.task, "PRIVATE", ["AC-1"])
        self.task["supplement"]["unfixed_head"] = self.task["head"]
        self.budget.update(remaining=150297)
        self.budget["by_role"].update(developer=dict(reserved=3, charged=75316),
                                       tester=dict(reserved=1, charged=39786),
                                       reviewer=dict(reserved=1, charged=38881),
                                       architect_accept=dict(reserved=1, charged=35152))
        before = deepcopy(self.state)
        self.assertIsNone(self.limit())
        progress = progress_estimate(self.state, self.budget)
        self.assertIn("one pass ~138925", progress)
        self.assertIn("evidence retry ~164031 (5 calls) short ~13734 tokens", progress)
        status = str(status_forecast(self.state, self.budget))
        self.assertIn("chief-guided return", status)
        self.assertIn("(6 calls)", status)
        self.assertNotIn("PRIVATE", status)
        self.assertEqual(self.state, before)
        with patch.dict(self.task, repair_read={"head": self.task["head"]}):
            route = self.route()
            self.assertIsNone(route.evidence_retry)
            self.assertIsNone(route.chief_retry)
            self.assertNotIn("evidence retry", progress_estimate(self.state, self.budget))

    def test_consumed_read_on_a_prior_head_leaves_only_the_chief_return(self):
        self.task.update(frozen_tests=self.suite.frozen, repairs=2, feedback=[
            dict(phase="architect_accept", kind="coverage", repair_counter="repairs",
                 repair_target="developer", head=self.task["head"])])
        request_extension(self.policy, self.task, "Verify corrected field", ["AC-1"])
        self.task["supplement"]["unfixed_head"] = self.task["head"]
        self.task["repair_read"] = dict(head="1" * 40, consumed=True)
        self.state["model_calls"] = self.policy["limits"]["model_calls"] - 5
        route = self.route()
        self.assertIsNone(route.evidence_retry)
        self.assertEqual(route.chief_retry.calls, 6)
        for text in (progress_estimate(self.state, self.budget), str(status_forecast(self.state, self.budget))):
            self.assertNotIn("evidence retry", text)
            self.assertIn("chief-guided return", text)
            self.assertIn("short 1 call", text)

    def test_last_early_correction_can_read_without_another_chief_call(self):
        self.task.update(repairs=2, frozen_tests=None, supplement=None, requested_files=[],
                         production_checks=[dict(head=self.task["head"], failed=["test_count"])],
                         feedback=[dict(kind="production_checks", phase="verify", repair_counter="repairs",
                                        repair_target="developer", head=self.task["head"])])
        route = self.route()
        self.assertIsNone(route.chief_retry)
        self.assertEqual(route.evidence_retry.calls, 5)
        self.assertEqual(route.evidence_retry.tokens, route.delivery + self.roles[0][1])
        for text in (progress_estimate(self.state, self.budget), str(status_forecast(self.state, self.budget))):
            self.assertIn("evidence retry", text)
            self.assertNotIn("chief-guided return", text)
        with patch.dict(self.task, production_checks=[]):
            self.assertIsNone(self.route().evidence_retry)
