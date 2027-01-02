"""First-review routing and independent checks for related validation failures."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_runtime import project_checks as checks
from agent_runtime.reasoning import provider_request
import test_project_checks as workflows
import test_project_quality_probes as fixtures


def finding(description, kind="correctness", severity="medium"):
    return dict(kind=kind, severity=severity, description=description)


class FirstReview(unittest.TestCase):
    def setUp(self):
        self.policy = {"project_workflow": {"quality_control": "v2", "delivery_economy": "v1"}}
        self.task = {"repairs": 0, "check_boundaries": {"architect": "stored"}}
        self.output = dict(data_boundary="internal", acceptance_evidence=[])
        self.defects = [finding("Mismatched identity"), finding("Unchecked state")]
        self.gap = finding("Missing control", "testing")

    def qualifies(self, *rows):
        return checks.systemic_finding(self.policy, self.task, self.output, rows)

    def test_multiple_defects_need_independent_signals_of_a_data_coverage_gap(self):
        self.assertFalse(self.qualifies(*self.defects))
        self.assertTrue(self.qualifies(*self.defects, self.gap))
        self.assertFalse(self.qualifies(*self.defects, self.gap, finding("Severe", "security", "high")))
        self.assertFalse(self.qualifies(self.defects[0], finding("  MISMATCHED  identity  "), self.gap))
        self.assertFalse(self.qualifies(self.defects[0], finding("Out of scope", "scope"), self.gap))
        self.assertFalse(self.qualifies(self.gap))
        self.output["acceptance_evidence"] = [dict(criterion_id="AC-1", status="gap")]
        self.assertTrue(self.qualifies(*self.defects))
        self.task["repairs"] = 1
        self.assertFalse(self.qualifies(*self.defects))

    def test_late_classification_frozen_matrix_and_historical_policy(self):
        rows = [*self.defects, finding("No observation", "evidence")]
        self.task.pop("check_boundaries")
        self.assertFalse(self.qualifies(*rows))
        self.output["data_boundary"] = "external"
        self.assertTrue(self.qualifies(*rows))
        self.output["data_boundary"] = "internal"
        self.task["frozen_tests"] = dict(checks=[dict(kind="malformed")])
        self.assertTrue(self.qualifies(*rows))
        del self.policy["project_workflow"]["delivery_economy"]
        self.assertFalse(self.qualifies(*rows))

    def test_fallback_keeps_sibling_defects_when_advice_is_unaffordable(self):
        project = fixtures.QualityProbes()
        project.setUp()
        policy = project.policy
        policy["project_workflow"].update(self.policy["project_workflow"])
        policy["limits"]["repairs"] = 2
        task = dict(self.task, frozen_tests=project.assemble(), head="b" * 40)
        frozen = deepcopy(task["frozen_tests"])
        engine = SimpleNamespace(policy=policy, task=task, item=lambda: dict(acceptance=project.criteria))
        output = dict(self.output, verdict="fix", summary="Related inputs")
        findings = [finding("First " + "x" * 4000), self.defects[1], self.gap, self.gap]
        self.assertEqual(checks.route_gap(engine, output, findings), "developer")
        self.assertEqual(task["frozen_tests"], frozen)
        self.assertEqual(task["supplement"]["unfixed_head"], task["head"])
        text = task["supplement"]["reason"]
        self.assertLessEqual(len(text), 2000)
        self.assertIn("First ", text)
        self.assertIn("Unchecked state", text)
        self.assertEqual(text.count("Missing control"), 1)
        self.assertIn("Related inputs", text)


class IndependentInputs(unittest.TestCase):
    def setUp(self):
        self.project = fixtures.QualityProbes()
        self.project.setUp()
        self.project.policy["project_workflow"]["delivery_economy"] = "v1"

    def test_compact_guidance_uses_existing_checks_and_keeps_repair_proof(self):
        project = self.project
        primary = project.request()
        self.assertIn("recomputing dependent IDs", primary["instructions"])
        self.assertIn("nested constraints", project.request("test_design")["instructions"])
        task = project.task
        suite = task["frozen_tests"] = project.assemble()
        self.assertEqual([r["variant"] for r in suite["checks"]], ["boundary", *fixtures.MATRIX])
        review = project.request("reviewer")
        self.assertIn("stale identity", review["instructions"])
        self.assertEqual(review["input"]["retrieval"]["independent_checks"]["observed"], suite["checks"])
        project.state["goal"]["items"][0]["description"] = "Read records."
        checks.request_extension(project.policy, task, "Missing input check", ["AC-1"])
        task["supplement"]["unfixed_head"] = "c" * 40
        payload = dict(phase="tester", goal=project.state["goal"])
        checks.add_contract(project.state, payload)
        text = provider_request(payload)["instructions"]
        self.assertIn("varying nested content", text)
        self.assertIn("must fail by assertion on unfixed_head", text)
        self.assertNotIn("malformed_variants", text)

    def test_older_requests_retain_previous_instructions_and_schema(self):
        project = self.project
        schema = project.request()["output_schema"]
        del project.policy["project_workflow"]["delivery_economy"]
        request = project.request()
        self.assertEqual(request["output_schema"], schema)
        self.assertNotIn("delivery_economy", request["input"]["retrieval"]["independent_checks"])
        self.assertNotIn("recomputing dependent IDs", request["instructions"])

    def test_independent_mutations_distinguish_conflict_from_nested_rejection(self):
        # A stale tag reaches the identity check even in a reader that accepts
        # any body. Only changing the tag as well exercises the body check.
        project = self.project
        suite = project.proposal["edits"][0]
        suite["content"] = fixtures.TESTS.replace(
            '"wrong_type": [{"id": True}]', '"wrong_type": [dict(first, body=[], tag="[]")]'
        ).replace(
            '"conflict": [first, {"id": 2, "parent": 3}]',
            '"conflict": [dict(first, body={"x": 1}, tag="{}")]'
        ).replace('"compatible": [{"id": 1}]', '"compatible": [dict(first, body={}, tag="{}")]')
        body = 'if not isinstance(entry.get("body", {}), dict):'
        tag = 'if entry.get("tag", "{}") != str(entry.get("body", {})):'
        product = fixtures.PRODUCT.replace("        seen.add(key)",
            f"        {tag}\n            return None\n        {body}\n            return None\n        seen.add(key)")
        frozen = project.assemble()
        module = frozen["edits"][0]["content"]
        ids = {row["variant"]: row["test_id"] for row in frozen["checks"]}
        good = fixtures.execute(self, module, product, 0)
        for check, variant in ((tag, "conflict"), (body, "wrong_type")):
            with self.subTest(variant=variant):
                result = fixtures.execute(self, module, product.replace(check, "if False:"), 1)
                self.assertEqual(result, {**good, ids[variant]: "failure"})


class FirstReviewDelivery(unittest.TestCase):
    """Run the public controller with real Git, unittest and an offline role peer."""

    def deliver(self, capacity):
        trial = workflows.ProjectChecks()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        trial.case.setup.extend(["--model-calls", str(capacity)])
        trial.records(review_bug=True)
        seen = []

        def answer(payload):
            phase = payload["phase"]
            seen.append(phase)
            if phase == "chief_plan":
                referral = payload["retrieval"]["architect_consultation"]
                self.assertEqual(referral["issue"]["kind"], "systemic_finding")
                self.assertEqual(len(referral["issue"]["findings"]), 3)
                self.assertEqual(referral["routes"]["fix"], "developer")
                self.assertNotIn("ready", referral["routes"])
                self.assertNotIn("test", referral["routes"])
                self.assertEqual(payload["retrieval"]["repair_scope"], checks.FAMILY_GUIDANCE)
                return dict(result=dict(verdict="fix", summary="Respect the whole byte domain.",
                                        requested_files=[], risk="low"), usage=dict(input_tokens=200, output_tokens=30))
            response = trial.reply(payload)
            if phase == "reviewer" and seen.count(phase) == 1:
                findings = response["result"]["findings"]
                # The bounded chief handoff must retain the second defect even
                # if a review repeats the testing gap for several scenarios.
                findings.extend([dict(findings[0]) for _ in range(8)])
                findings.append(finding("Counts above 255 must be rejected."))
            if phase == "developer" and seen.count(phase) == 2:
                self.assertEqual(payload["retrieval"]["repair_scope"], checks.FAMILY_GUIDANCE)
                edit, = response["result"]["replacements"]
                edit["content"] = edit["content"].replace("n >= 0", "0 <= n <= 255")
            if phase == "tester" and seen.count(phase) == 2:
                reason = payload["retrieval"]["independent_checks"]["supplement"]
                self.assertIn("boolean", reason)
                self.assertIn("255", reason)
                edit, = response["result"]["edits"]
                edit["content"] = edit["content"].replace("variant == 'revision'",
                                                          "True if variant == 'revision' else 256")
            return response

        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=answer):
            out = trial.invoke(*trial.args, answer="run", expected=2)
        self.assertIn("NEEDS_DECISION", out)
        state = trial.state()
        task = state["task"]
        self.assertEqual(state["model_calls"], len(seen))
        self.assertEqual(task["repairs"], 1)
        self.assertEqual(task["repair_proof"]["unfixed_head"], trial.review_head)
        self.assertEqual(len(task["repair_proof"]["failed"]), 2)
        self.assertEqual(task["candidate_evidence"]["junit"]["failed_identities"], [])
        self.assertFalse(task.get("merge_sha"))
        self.assertEqual(seen[-4:], ["developer", "tester", "reviewer", "architect_accept"])
        return trial, seen, task

    def test_one_advisory_turn_before_repair_covers_both_issues(self):
        trial, seen, _ = self.deliver(20)
        self.assertEqual(seen.count("chief_plan"), 1)
        self.assertEqual(seen[-6:-4], ["reviewer", "chief_plan"])
        summary = trial.invoke("context", "--summary")
        self.assertIn("systemic_finding", summary)
        self.assertNotIn("Counts above", summary)

    def test_reserved_delivery_preempts_advice_without_waiving_proof(self):
        _, seen, task = self.deliver(11)
        self.assertNotIn("chief_plan", seen)
        skipped, = task["consultation_skips"]
        self.assertEqual(skipped["kind"], "systemic_finding")
        self.assertEqual(skipped["code"], "MODEL_BUDGET_EXHAUSTED")
