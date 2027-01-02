"""One private source correction and independent proof for a mixed review."""
from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from agent_runtime import project_checks, project_coordination as coordination, project_evidence
from agent_runtime.context import role_view
from agent_runtime.io import Closed
from agent_runtime.project_context import downstream_roles
from agent_runtime.project_efficiency import prompt_view
from agent_runtime.prompts import PROJECT_PROFILE
from agent_runtime.store import Store
from agent_runtime.workflow import require_evidence
from agent_runtime.controller import Controller
import test_project_coordination as workflows
import test_project_guard_coordination as guards


class MixedDelivery(TestCase):
    def setUp(self):
        peer = self.peer = workflows.Coordinated()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        self.trial = peer.trial
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.answer))
        self.quoted = []
        self.corrected = []

    def answer(self, payload):
        phase = payload["phase"]
        if phase == "developer":
            if self.trial.observed.count(phase):
                self.corrected.append(payload)
            # The first revision accepts a boolean as an integer.
            return self.trial.reply(payload)
        if phase == "architect_accept" and self.trial.observed.count("developer") == 1:
            self.assertNotIn("Reject boolean counts", str(payload))
            self.assertNotIn("Check boolean values.", str(payload))
            self.assertNotIn("unfixed_head", payload["retrieval"]["independent_checks"])
        response = self.peer.answer(payload)
        result = response["result"]
        if phase == "reviewer" and self.trial.observed.count(phase) == 1:
            result["findings"].append(dict(kind="correctness", severity="medium",
                                           description="Reject boolean counts, including True."))
            self.before = payload["task"]["head"]
        if phase == "tester" and self.peer.extensions:
            check = payload["retrieval"]["independent_checks"]
            self.assertEqual(check["unfixed_head"], self.before)
            self.assertNotEqual(payload["task"]["head"], self.before)
            # The production defect must be reproduced. A pure proof gap may
            # already pass on the unfixed tree.
            result["coverage_links"][0]["test"] = "AC-1/neighbor"
            result["coverage_links"][1]["test"] = "AC-1/revision"
        return response

    def drive(self, *, grant=True):
        original = coordination._affordable

        def inspect(engine, batch):
            state = deepcopy(engine.state)
            quote = deepcopy(state)
            quote["task"].update(coverage_review=batch, phase="architect_accept")
            self.assertEqual(downstream_roles(quote, "architect_accept"),
                             ["developer", "tester", "reviewer", "architect_accept"])
            ledger = engine.store.token_budget.path
            before = ledger.read_bytes()
            with patch.object(Store, "save", side_effect=AssertionError("forecast wrote state")), \
                    patch.object(Store, "effect", side_effect=AssertionError("forecast dispatched")):
                for error in (FileNotFoundError(), Closed("Missing planned input.")):
                    with patch.object(coordination, "_developer_request", side_effect=error):
                        self.assertFalse(original(engine, batch))
                with patch.object(coordination, "_developer_request", side_effect=Closed(
                        "Token ledger mismatch", code="TOKEN_LEDGER_MISMATCH")):
                    with self.assertRaisesRegex(Closed, "ledger mismatch"):
                        original(engine, batch)
                # The previous trial had calls left but only 65,131 tokens.
                budget = engine.store.token_budget.report()
                budget.update(remaining=65131)
                budget["by_role"]["developer"].update(reserved=1, charged=35976)
                budget["by_role"]["tester"].update(reserved=1, charged=33975)
                with patch.object(engine.store.token_budget, "report", return_value=budget):
                    self.assertFalse(original(engine, batch))
                if grant:
                    choice = original(engine, batch)
                else:
                    # The mandatory pass fits. A fifth slot for advice would
                    # displace the final review on the repaired candidate.
                    with patch.dict(engine.policy["limits"], model_calls=state["model_calls"] + 4):
                        choice = original(engine, batch)
            self.assertEqual(state, engine.state)
            self.assertEqual(ledger.read_bytes(), before)
            if coordination.production_required(batch["review"]):
                self.quoted.append(choice)
            return choice

        with patch.object(coordination, "_affordable", side_effect=inspect):
            state = self.peer.drive()
        self.assertEqual(self.quoted, [grant])
        self.assertEqual(len(self.corrected), 1)
        row = self.corrected[0]["task"]["feedback"][-1]
        self.assertEqual(row["findings"]["sample"][0]["kind"], "correctness")
        task = state["task"]
        self.assertEqual(task["repairs"], 1)
        self.assertEqual(task.get("test_repairs", 0), 0)
        self.assertEqual(len(task["frozen_tests"]["edits"]), 2)
        self.assertEqual(task["repair_proof"]["unfixed_head"], self.before)
        self.assertTrue(any(name.endswith("_revision") for name in task["repair_proof"]["failed"]))
        self.assertEqual(task["candidate_evidence"]["junit"]["failed_identities"], [])
        self.assertNotIn("chief_plan", self.trial.observed)
        self.assertEqual(self.trial.observed[-4:], ["developer", "tester", "reviewer", "architect_accept"])
        self.assertEqual(self.peer.extensions[0][1]["required_test"], "AC-1/revision")
        self.assertEqual(len(task["frozen_tests"]["case_bindings"]), len(self.peer.extensions[0]))
        self.assertNotIn("coverage_review", task)
        self.assertFalse(task.get("merge_sha"))
        require_evidence(Controller(self.trial.project.root()))
        return task

    def test_blind_opinion_keeps_the_defect_and_consolidates_each_test_gap(self):
        self.drive()
        self.assertEqual([r for r, _ in self.peer.reviews], ["reviewer", "architect_accept"] * 2)
        self.assertEqual([c["kind"] for c in self.peer.extensions[0]], ["testing", "correctness", "testing"])
        self.trial.invoke("approve", answer="approve")
        self.trial.invoke("resume")
        self.assertEqual(self.trial.state()["status"], "COMPLETED")
        self.assertEqual(self.trial.case.git("status", "--porcelain"), "")

    def test_scarce_route_uses_the_same_repair_without_a_paid_opinion(self):
        self.peer.gaps.clear()
        self.drive(grant=False)
        self.assertEqual([r for r, _ in self.peer.reviews], ["reviewer", "reviewer", "architect_accept"])
        self.assertEqual([c["kind"] for c in self.peer.extensions[0]], ["testing", "correctness"])


class ProofHandoff(TestCase):
    def mixed(self):
        task = dict(risk="medium", head="a", base="b", attempt=1, spec_hash="c",
                    frozen_tests=dict(edits=[dict(path="first.py")]))
        features = dict(coordinated_review="v1", independent_checks="unittest/v1",
                        autonomous_repair="v1", architect_consultation="v1")
        policy = dict(project_workflow=features, test_paths=["first.py", "second.py"], limits={"repairs": 2})
        engine = SimpleNamespace(policy=policy, task=task, state=dict(policy=policy, task=task),
                                 store=SimpleNamespace(last_effect_id="e"))
        bug = dict(kind="correctness", severity="medium", description="Check optional nested fields.")
        review = dict(verdict="fix", summary="Mixed repair", findings=[bug, guards.finding("Test non-model.")],
                      acceptance_evidence=[])
        return engine, review

    def test_compatibility_gap_cannot_redirect_an_unscoped_production_defect(self):
        engine, review = self.mixed()
        task = engine.task
        task.update(role_results={}, phase="architect_accept")
        criteria = [dict(id="AC-1", kind="behavior"), dict(id="AC-2", kind="compatibility")]
        engine.item = lambda: dict(acceptance=criteria)
        second = dict(verdict="fix", summary="Additional proof", findings=[guards.finding("Keep format.")],
                      acceptance_evidence=[dict(criterion_id="AC-2", status="gap", evidence="Missing format.")])
        with patch.object(coordination, "_affordable", return_value=True), \
                patch.object(coordination, "downstream_roles", return_value=["architect_accept"]):
            self.assertTrue(coordination.collect(engine, "reviewer", review))
        result = coordination.combine(task, "architect_accept", second)
        self.assertEqual(project_checks.route_gap(engine, result, result["findings"]), "developer")
        extra = task["supplement"]
        self.assertEqual(extra["criteria"], ["AC-1", "AC-2"])
        self.assertEqual(extra["reproduce_criteria"], ["AC-1"])
        self.assertEqual(extra["cases"][0]["required_test"], "AC-1/revision")
        self.assertEqual(extra["cases"][-1]["criteria"], ["AC-2"])

    def test_only_eligible_mixed_defects_can_use_an_extra_opinion(self):
        engine, review = self.mixed()
        task, features = engine.task, engine.policy["project_workflow"]
        bug = review["findings"][0]
        with patch.object(coordination, "_affordable", return_value=True) as price, \
                patch.object(coordination, "downstream_roles", return_value=["architect_accept"]):
            for record, changes in (
                    (bug, dict(kind="security")), (bug, dict(severity="high")), (bug, dict(severity="critical")),
                    (review, dict(findings=[bug])), (review, dict(verdict="blocked")),
                    (features, dict(architect_consultation="off")), (task, dict(repairs=2)),
                    (task, dict(risk="high")), (task, dict(critical=True)), (task, dict(revision_hunks=["H"]))):
                with self.subTest(changes=changes), patch.dict(record, changes):
                    self.assertFalse(coordination.collect(engine, "reviewer", review))
                    self.assertNotIn("coverage_review", task)
            price.assert_not_called()
            self.assertTrue(coordination.collect(engine, "reviewer", review))
            price.assert_called_once()

    def test_paired_reminders_stay_in_the_audit_and_reach_the_tester_once(self):
        task = guards.pending()
        raw = guards.review()
        raw["findings"][0] = guards.finding("[G1] Change only the durable request.")
        raw["findings"].append(dict(kind="correctness", severity="medium",
                                    description="Reject malformed nested values."))
        review = project_evidence.review(task, raw, batch=True)
        reason = "\n".join([*(f["description"] for f in review["findings"]), "Keep this guidance."])
        extra = dict(unfixed_head="a", criteria=["AC-1"], reason=reason, guard_repairs=review["guard_repairs"])
        coordination.attach(extra, coordination.obligations(review, "reviewer"))
        task.update(supplement=extra, feedback=[dict(kind="coverage", phase="reviewer", head="a",
                    repair_target="developer", findings=review["findings"])])
        before = deepcopy(task)
        source = role_view(task, "developer")["feedback"][0]["findings"]
        self.assertEqual([f["kind"] for f in source["sample"]], ["correctness", "testing", "testing"])
        checks = dict(evidence_review="v1", delivery_economy="v1", coordinated_review="v1",
                      cases=extra["cases"], supplement=reason)
        payload = dict(task=dict(id="task"), phase="tester",
                       retrieval=dict(codex_profile=PROJECT_PROFILE, independent_checks=checks))
        view = prompt_view(payload)["retrieval"]["independent_checks"]
        self.assertEqual(view["supplement"], "Keep this guidance.")
        self.assertEqual(view["cases"], extra["cases"])
        self.assertEqual(checks["supplement"], reason)
        self.assertEqual(len(extra["cases"]), 3)
        self.assertIn("only the durable request", extra["cases"][0]["description"])
        self.assertIn("pending and consumed hashes", extra["cases"][0]["guard_evidence"])
        self.assertEqual(len(task["feedback"][0]["findings"]), 5)
        self.assertEqual(task, before)

        # A separate finding with the same wording is ambiguous. Show
        # both, retaining their original positions relative to each other.
        reminder = guards.finding(extra["cases"][0]["guard_evidence"])
        task["feedback"][0]["findings"].append(reminder)
        sample = role_view(task, "developer")["feedback"][0]["findings"]["sample"]
        self.assertEqual(sample.count(reminder), 2)

    def test_literal_differences_in_two_inputs_cannot_share_a_case(self):
        a = guards.finding("Reject 'a b'.")
        b = guards.finding("Reject 'a  b'.")
        review = dict(findings=[a, b, dict(a)], acceptance_evidence=[])
        cases = coordination.obligations(review, "reviewer")
        self.assertEqual([c["description"] for c in cases], [a["description"], b["description"]])
