"""Quality decisions must preserve evidence, limits, and independent judgment."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from unittest import TestCase
from unittest.mock import patch

from agent_runtime import project_consult as chief
from agent_runtime.contracts import validate_configuration
from agent_runtime.io import Closed
from agent_runtime.project_forecast import print_remaining_forecast, status_forecast
from agent_runtime.project_handoff import quality_handoff
from agent_runtime.prompts import PROJECT_PROFILE
from agent_runtime.reasoning import provider_request
from agent_runtime.token_budget import TokenBudget
import test_project_checks as fixtures
import test_project_delivery_reserve as budgets


class QualityControl(TestCase):
    def setUp(self):
        floor = self.floor = budgets.DeliveryFloor()
        self.addCleanup(floor.doCleanups)
        floor.setUp()
        self.engine = floor.engine
        self.state, self.task = floor.state, floor.task
        self.engine.goal = self.state["goal"]
        self.engine.repo.context = lambda head, paths, maximum: {}
        self.state.update(status="RUNNING", model_calls=10)
        policy = self.engine.policy
        policy["project_workflow"]["quality_control"] = "v2"
        policy["limits"].update(repairs=2, model_calls=20)
        self.task.pop("supplement")
        self.blocking = [dict(kind="correctness", severity="medium", description="Observed a second error")]
        self.result = dict(verdict="fix", summary="A second counterexample", findings=self.blocking,
                           acceptance_evidence=[dict(criterion_id="AC-1", status="gap")])
        self.task.update(id="TASK-1", attempt=1, phase="reviewer", spec_hash="c" * 64, turn=8,
                         role_results={"reviewer": self.result})

    def refer(self):
        return chief.quality_referral(self.engine, "reviewer", self.result, self.blocking)

    def test_scope_and_severity_cannot_be_downgraded(self):
        for state in (dict(repairs=0), dict(repairs=2), dict(revision_hunks=["pinned"]),
                      dict(consultations=[dict(role="reviewer")])):
            with patch.dict(self.task, state):
                self.assertFalse(self.refer())
        with patch.dict(self.state, pending={"kind": "model"}):
            self.assertFalse(self.refer())
        with patch.dict(self.blocking[0], severity="critical"):
            self.assertFalse(self.refer())
        with patch.dict(self.engine.policy["project_workflow"], quality_control=None):
            self.assertFalse(self.refer())
        self.result["verdict"] = "replan"
        self.assertTrue(self.refer())
        self.assertEqual(chief.route_options(self.state), {"replan": "architect"})

    def test_optional_advice_never_displaces_delivery(self):
        for constraint in ("calls", "total", "role"):
            settings = dict(total=1 if constraint == "total" else 400000, output_reserve=2000,
                            overhead=10000, limits={"chief_plan": 1} if constraint == "role" else {})
            self.engine.policy["limits"]["tokens"] = settings
            ledger = self.engine.store.token_budget = TokenBudget(self.floor.home / constraint, **settings)
            self.state["model_calls"] = 16 if constraint == "calls" else 10
            before, initial = deepcopy(self.state), ledger.report()
            self.assertFalse(self.refer())
            skipped = self.task.pop("consultation_skips")
            self.assertEqual(skipped[0]["code"], "MODEL_BUDGET_EXHAUSTED" if constraint == "calls"
                             else "TOKEN_BUDGET_EXHAUSTED")
            self.assertEqual(self.state, before)
            self.assertEqual(ledger.report(), initial)

    def test_replan_from_a_risk_gate_includes_the_developer(self):
        self.task.pop("frozen_tests")
        self.task.update(phase="test_design", risk_gate_return="verify")
        self.assertTrue(chief.request(self.engine, "test_design", "New design required"))
        before = deepcopy(self.state)
        paths = {action: steps for action, _, _, steps in chief.recovery_routes(self.state)}
        self.assertIn("developer", paths["replan"])
        self.assertNotIn("developer", paths["ready"])
        self.assertEqual(self.state, before)

    def test_replacement_prices_the_complete_viable_repair_and_keeps_the_unknown_charge(self):
        from agent_runtime.project_budget import _replacement_reserve
        from agent_runtime.terminal_review import _replacement_preview
        self.assertTrue(self.refer())
        self.state["pending"] = dict(id="lost", request=dict(payload=dict(phase="chief_plan")))
        self.state["model_calls"] = 15
        ledger = self.engine.store.token_budget
        before = deepcopy(self.state)
        _, _, returning, steps = next(t for t in chief.recovery_routes(self.state) if t[0] == "fix")
        self.assertEqual(steps, ["developer", "tester", "reviewer", "architect_accept"])
        reserve = sum(ledger.estimate(chief.reserve_request(returning, role)) for role in steps)
        self.assertEqual(_replacement_reserve(ledger, self.state, 14500, strict=True), reserve)
        self.assertEqual(self.state, before)
        self.state["model_calls"] += 1
        self.engine.store.state = self.state
        with self.assertRaisesRegex(Closed, "at least 5 calls"):
            _replacement_preview(self.engine.store, wait=False)
        with self.assertRaisesRegex(Closed, "No chief return route"):
            _replacement_reserve(ledger, self.state, 14500, strict=True)
        self.assertEqual(_replacement_reserve(ledger, self.state, 14500, strict=False), reserve)
        with redirect_stdout(StringIO()) as out:
            print_remaining_forecast(self.state, ledger.report(), 14500)
        self.assertIn("insufficient calls", out.getvalue())

    def test_long_test_findings_do_not_hide_a_later_defect(self):
        self.blocking[:0] = [dict(kind="testing", severity="medium", description="T" * 4000)] * 8
        self.assertTrue(self.refer())
        issue = self.task["consultation"]
        self.assertEqual(len(issue["findings"]), 6)
        self.assertEqual(issue["kinds"], ["correctness", "testing"])
        amended = chief._return_state(self.state, "fix")
        reason = amended["task"]["supplement"]["reason"]
        self.assertIn("Observed a second error", reason)
        self.assertIn("A second counterexample", reason)
        self.assertLessEqual(len(reason), 2000)

    def test_pure_refactor_does_not_invent_a_behavioral_defect(self):
        self.blocking[0]["kind"] = "architecture"
        self.result.update(verdict="replan", acceptance_evidence=[])
        self.assertFalse(self.refer())
        self.assertNotIn("consultation", self.task)

    def test_chief_forecast_accounts_for_reproduction_and_repeated_reviews(self):
        self.assertTrue(self.refer())
        self.assertEqual(self.task["phase"], "chief_plan")
        budget = self.engine.store.token_budget.report()
        before = deepcopy(self.state)
        with redirect_stdout(StringIO()) as out:
            print_remaining_forecast(self.state, budget, None)
        text = out.getvalue()
        self.assertIn("Chief route fix | chief_plan -> developer -> tester -> reviewer -> architect_accept", text)
        self.assertIn("Chief route replan | chief_plan -> architect -> test_design -> developer -> tester", text)
        self.assertNotIn("A second counterexample", text)
        self.assertEqual(self.state, before)
        self.assertNotIn("supplement", self.task)
        self.assertEqual(self.engine.store.token_budget.report(), budget)

    def test_admission_shortfall_and_pending_calls_are_reported_separately(self):
        self.task.update(phase="await_human", resume_phase="reviewer")
        self.state.update(status="BLOCKED_POLICY", diagnostic=dict(code="TOKEN_BUDGET_EXHAUSTED",
                          details=dict(scope="run", estimated=73913, delivery_reserve=25417)))
        budget = self.engine.store.token_budget.report()
        budget["remaining"] = 71943
        from agent_runtime.project_context import reserve_tokens
        later = reserve_tokens(self.engine.store.token_budget, self.state, "reviewer")
        self.state["diagnostic"]["details"]["delivery_reserve"] = later
        self.assertIn("short by 1970", str(status_forecast(self.state, budget)))
        self.state["pending"] = {"kind": "model"}
        self.assertEqual(status_forecast(self.state, budget), [])

    def test_handoff_has_no_prior_conclusions_and_never_credits_a_stale_head(self):
        task = self.task
        task["check_boundaries"] = {"tester": "stored", "reviewer": "external"}
        task["candidate_evidence"] = dict(head=task["base"], base=task["base"], spec_hash=task["spec_hash"],
                                          junit=dict(executed_identities=["one"]), passed=True)
        task["frozen_tests"].update(hash="h", repair_proofs=[dict(unfixed_head="d" * 40, test_hash="h")])
        review = dict(head=task["head"], base=task["base"], truncated=False)
        self.engine.repo.changed = lambda base, head: ["app.py", self.floor.path]
        self.engine.repo.read = lambda head, path: b"old\n" if head != task["head"] else b"new\n"
        payload = dict(phase="challenge_review", retrieval={"change_review": review})
        quality_handoff(self.engine, payload)
        info = payload["retrieval"]["quality_handoff"]
        self.assertNotIn("passed_on_current_head", info)
        self.assertNotIn("repair_delta", info)
        self.assertNotIn("A second counterexample", str(info))
        self.assertEqual(info["boundaries"], ["stored"])
        task["candidate_evidence"]["head"] = task["head"]
        quality_handoff(self.engine, payload)
        info = payload["retrieval"]["quality_handoff"]
        self.assertEqual(info["repair_delta"]["first_line_added_removed"], {"app.py": [[1, 1, 1]]})
        self.assertIn("full change", provider_request(payload)["instructions"])

    def test_direct_codex_uses_one_unchanged_copy_of_the_owner_criterion(self):
        row = dict(id="AC-1", text="Preserve the public contract. " * 20)
        payload = dict(phase="tester", retrieval={}, goal=dict(items=[dict(acceptance=[row])]),
                       criteria=[dict(row, stage="candidate")])
        before = deepcopy(payload)
        quality_handoff(self.engine, payload)
        self.assertEqual(payload["criteria"], before["criteria"])
        payload["retrieval"]["codex_profile"] = PROJECT_PROFILE
        quality_handoff(self.engine, payload)
        self.assertEqual(payload["goal"], before["goal"])
        self.assertEqual(payload["criteria"], [dict(id="AC-1", stage="candidate")])
        self.assertEqual(str(payload).count(row["text"]), 1)

    def test_quality_cannot_be_enabled_without_independent_authority(self):
        policy = self.engine.policy
        policy["project_workflow"]["review_code"] = False
        policy["project_workflow"].pop("architect_consultation")
        with self.assertRaisesRegex(Closed, "requires bounded chief"):
            validate_configuration(policy, self.state["goal"])


class UnclearCoverage(TestCase):
    def test_review_gap_without_a_diagnosis_is_referred_and_retested(self):
        trial = fixtures.ProjectChecks()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        trial.records(review_gap=True)
        seen = []

        def answer(payload):
            phase = payload["phase"]
            seen.append(phase)
            if phase == "chief_plan":
                referral = payload["retrieval"]["architect_consultation"]
                self.assertEqual(referral["issue"]["kind"], "coverage_gap")
                self.assertEqual(referral["routes"], {"test": "tester"})
                return dict(result=dict(verdict="test", summary="Test the omitted input boundary.",
                                        requested_files=[], risk="low"), usage=dict(input_tokens=200, output_tokens=30))
            response = trial.reply(payload)
            if phase == "reviewer" and seen.count("reviewer") == 1:
                response["result"].update(verdict="ready", findings=[])
            return response

        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=answer):
            out = trial.invoke(*trial.args, answer="run", expected=2)
        self.assertIn("NEEDS_DECISION", out)
        self.assertEqual(seen.count("chief_plan"), 1)
        self.assertEqual(seen[seen.index("chief_plan") + 1], "tester")
        self.assertEqual(seen.count("reviewer"), 2)
        self.assertIn("coverage_gap", trial.invoke("context", "--summary"))
        self.assertIn("Chief decision | attempt 1 | coverage_gap", trial.invoke("diff"))
        self.assertFalse(trial.state()["task"].get("merge_sha"))
