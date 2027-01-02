"""Cost and recovery decisions for fresh projects, without model generation."""
from copy import deepcopy
from unittest import TestCase

from agent_runtime import project_consult as chief
from agent_runtime import project_repair_report as report
from agent_runtime.project_capacity import capacity
from agent_runtime.project_evidence import review
import test_project_repair_limits as fixtures


class AutonomousDelivery(TestCase):
    def setUp(self):
        trial = fixtures.SeparateRepairs()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        self.runtime, self.quality = trial.fixture, trial.quality
        self.task, self.policy = trial.task, trial.policy
        self.policy["project_workflow"]["autonomous_repair"] = "v1"

    def test_shared_criterion_or_prior_correction_does_not_make_a_repeat(self):
        result = self.quality.result
        self.task.update(test_repairs=1, baseline_repairs=1, feedback=[
            dict(kind="coverage", causes=chief.causes(self.task, result))])
        finding, = self.quality.blocking
        finding["description"] = "Different evidence on the same criterion"
        self.assertFalse(self.quality.refer())
        self.assertNotIn("consultation", self.task)
        finding["description"] = "Observed  a second\nerror"
        self.assertTrue(self.quality.refer())
        self.assertEqual(self.task["consultation"]["kind"], "repeat_finding")
        payload = chief._payload(self.runtime.engine)
        self.assertNotIn("causes", payload["retrieval"]["architect_consultation"]["issue"])
        self.assertEqual(self.runtime.ledger.report()["reserved"], 0)

    def test_identical_trials_survive_rewording_but_not_changes_to_the_guard(self):
        self.task["guard_checks"] = [dict(path="app.py", status="survived",
                                          original_sha256="a"*64, mutated_sha256="b"*64)]
        result = self.quality.result
        result["guard_assessments"] = [dict(id="G1", status="gap")]
        before = set(chief.causes(self.task, result))
        result["findings"][0]["description"] = "Still missing a discriminating case"
        self.assertEqual(len(before.intersection(chief.causes(self.task, result))), 1)
        self.task["guard_checks"][0]["mutated_sha256"] = "c"*64
        self.assertTrue(before.isdisjoint(chief.causes(self.task, result)))

    def test_second_blocker_requires_changed_head_and_new_reason_and_is_bounded(self):
        def refer():
            return chief.request(self.runtime.engine, "reviewer", "Cannot validate the evidence")

        def record():
            issue = self.task.pop("consultation")
            self.task.setdefault("consultations", []).append(dict(issue, head=self.task["head"]))
            self.task["phase"] = "reviewer"

        self.assertTrue(refer())
        record()
        finding, = self.quality.blocking
        finding["description"] = "Other problem"
        self.assertFalse(refer())
        self.task["head"] = "c" * 40
        finding["description"] = "Observed a second error"
        self.assertFalse(refer())
        finding["description"] = "Other problem"
        self.assertTrue(refer())
        record()
        self.task["head"] = "d" * 40
        finding["description"] = "Another problem"
        self.assertFalse(refer())

    def test_explicit_gap_on_blocked_review_cannot_be_routed_to_advice_only(self):
        self.task["guard_checks"] = [dict(path="app.py", line=4, call_line=21, status="survived", failed=[])]
        raw = dict(summary="Need evidence", verdict="blocked", findings=[], acceptance_evidence=[],
                   guard_assessments=[dict(id="G1", status="gap", test_id="", reason="Missing control")])
        effective = review(self.task, raw, batch=True)
        self.assertTrue(chief.request(self.runtime.engine, "reviewer", raw["summary"], review=effective))
        self.assertEqual(chief.route_options(self.runtime.state), {"test": "tester"})
        self.assertEqual(raw["findings"], [])
        self.assertIn("call line 21", self.task["consultation"]["findings"][0]["description"])

    def test_retry_prices_observed_return_for_discretionary_advice_only(self):
        self.runtime.settle(["tester", "reviewer"], 76000)
        self.quality.blocking[0]["kind"] = "testing"
        self.task.update(feedback=[dict(causes=chief.causes(self.task, self.quality.result))])
        self.assertTrue(self.quality.refer())
        self.assertEqual(chief.route_options(self.runtime.state), {"test": "tester"})

        def reserve():
            return chief.replacement_reserve(self.runtime.ledger, self.runtime.state, 14500, strict=True)

        discretionary = reserve()
        self.task["consultation"]["kind"] = "blocked"
        self.assertGreater(discretionary, reserve())
        self.assertGreater(discretionary, 76000)

    def test_baseline_quote_expires_on_use_and_preserves_a_planning_lookup(self):
        self.task.pop("frozen_tests")
        first = self.runtime.plan("architect")
        self.assertTrue(first.initial_correction)
        self.assertGreaterEqual(first.optional_calls, 1)
        self.task["baseline_repairs"] = 1
        later = self.runtime.plan("architect")
        self.assertFalse(later.initial_correction)
        self.assertEqual(first.extra_calls, later.extra_calls + 1)
        self.assertGreater(first.extra_tokens, later.extra_tokens)
        self.assertEqual(self.runtime.ledger.report()["reserved"], 0)

    def test_measured_costs_protect_later_role_caps_without_charging_the_ledger(self):
        self.runtime.settle(["tester", "reviewer"], 76000)
        self.policy["limits"]["tokens"]["limits"] = {"reviewer": 70000}
        budget = self.runtime.ledger.report()
        budget["by_role"]["reviewer"]["remaining"] = 32000
        before = deepcopy(budget)
        room = capacity(self.runtime.state, budget, [("tester", 29000), ("reviewer", 15000)])
        self.assertEqual(room.delivery_margin, 23000)
        self.assertEqual(room.optional_tokens, 0)
        self.assertEqual(budget, before)
        self.assertEqual(self.runtime.ledger.report()["charged"], 76000)

    def test_private_repair_text_stays_out_of_public_summary(self):
        task = {"feedback": [dict(phase="independent_baseline", repair_target="tester",
                                  repair_counter="baseline_repairs", detail="PRIVATE",
                                  test_mismatch={"execution_errors": {"total": 2, "sample": ["PRIVATE"]}}),
                             dict(phase="PRIVATE", kind="PRIVATE", repair_counter="repairs",
                                  findings=[{"description": "PRIVATE"}])]}
        text = list(report.summaries(task))
        self.assertIn("test errors 2", text[0])
        self.assertIn("findings 1", text[1])
        self.assertNotIn("PRIVATE", str(text))
        self.assertEqual(sum("PRIVATE" in line for line in report.details(task)), 3)
