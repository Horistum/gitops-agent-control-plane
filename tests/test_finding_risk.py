"""Defect severity drives repair and owner review independently of change risk."""
import copy
from pathlib import Path
import tempfile
import unittest

from agent_runtime.actions import action, upgrade
from agent_runtime.authorization import approval_binding
from agent_runtime.controller import Controller
from agent_runtime.decisions import decision_document
from agent_runtime.formatting import decision_table
from agent_runtime.io import Closed
from runtime_support import InProcessProvider, build_product, goal, policy


class FindingRiskTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        product = self.root / "product"
        build_product(product, two=True)
        self.policy = policy(product)
        self.policy.update(challenge=False, adaptive_agent_graph=True)
        self.goal = goal()
        self.goal["risk_ceiling"] = "medium"

    def start(self, severity=None, risk="low", *, phase="reviewer", verdict="ready"):
        def report_once(payload, result, _call):
            if payload["phase"] != phase or any(c["phase"] == phase for c in model.calls[:-1]):
                return
            result.update(verdict=verdict, risk=risk)
            if severity:
                result["findings"] = [{"kind": "correctness", "severity": severity,
                                       "description": "Handle empty input."}]

        model = InProcessProvider(report_once)
        engine = Controller.start(self.root / "run", self.policy, self.goal, trusted_local=True)
        engine.reasoning = model
        return engine

    def drive(self, engine):
        for _ in range(90):
            report = engine.tick()
            if report["status"] != "RUNNING":
                return report
        self.fail("Run did not reach a stable state")

    def test_high_defect_is_repaired_and_exact_candidate_needs_owner_even_after_replan(self):
        engine = self.start("high", verdict="fix")
        first = self.drive(engine)
        self.assertEqual((first["status"], first["approval_purpose"]), ("NEEDS_DECISION", "candidate-merge"))
        self.assertEqual((engine.task["risk"], engine.task["repairs"]), ("low", 1))
        phases = [p["phase"] for p in engine.reasoning.calls]
        self.assertEqual((phases.count("developer"), phases.count("reviewer")), (2, 2))
        self.assertNotIn("chief_plan", phases)
        self.assertEqual(engine.repo.resolve("main"), engine.task["base"])
        doc = decision_document(engine.state)
        self.assertIn("reviewer / high", decision_table(doc))
        changed = copy.deepcopy(engine.state)
        changed["approval_findings"]["TASK-1"][0]["findings_hash"] = "0" * 64
        self.assertNotEqual(doc["binding"], approval_binding(changed))

        action(engine.root, "replan")
        engine = Controller(engine.root, reasoning=engine.reasoning)
        next_review = self.drive(engine)
        self.assertEqual(next_review["status"], "NEEDS_DECISION")
        self.assertEqual(engine.task["risk"], "low")
        self.assertEqual(decision_document(engine.state)["approval_findings"], doc["approval_findings"])
        self.assertNotEqual(next_review["approval"], first["approval"])
        with self.assertRaises(Closed):
            action(engine.root, "approve", first["approval"])
        action(engine.root, "approve", next_review["approval"])
        self.assertEqual(self.drive(engine)["status"], "COMPLETED")

    def test_critical_finding_overrides_ready_verdict_but_scope_is_item_local(self):
        self.goal = goal(two=True)
        self.goal["risk_ceiling"] = "low"
        engine = self.start("critical")
        held = self.drive(engine)
        self.assertEqual(held["status"], "NEEDS_DECISION")
        self.assertEqual(engine.task["repairs"], 1)
        self.assertIn("critical", held["reason"])
        action(engine.root, "approve", held["approval"])
        final = self.drive(engine)
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["completed"], ["TASK-1", "TASK-2"])

    def test_medium_defect_requires_repair_but_no_false_risk_escalation(self):
        self.goal["risk_ceiling"] = "low"
        engine = self.start("medium")
        final = self.drive(engine)
        self.assertEqual(final["status"], "COMPLETED")
        completed = engine.state["archive"][-1]
        self.assertEqual((completed["risk"], completed["repairs"]), ("low", 1))

    def test_explicit_medium_risk_survives_repair_and_new_attempt(self):
        engine = self.start("medium", risk="medium", verdict="fix")
        held = self.drive(engine)
        self.assertEqual(held["status"], "NEEDS_DECISION")
        self.assertEqual((engine.task["risk"], engine.task["repairs"]), ("medium", 1))
        self.assertFalse(decision_document(engine.state)["approval_findings"])
        action(engine.root, "replan")
        engine = Controller(engine.root, reasoning=engine.reasoning)
        self.assertEqual(self.drive(engine)["status"], "NEEDS_DECISION")
        self.assertEqual((engine.task["attempt"], engine.task["risk"]), (2, "medium"))

    def test_real_assessment_above_ceiling_stops_without_permitting_paid_replan(self):
        engine = self.start("high", risk="high", verdict="fix")
        held = self.drive(engine)
        self.assertEqual(held["status"], "BLOCKED_POLICY")
        self.assertEqual(held["diagnostic"]["code"], "RISK_CEILING")
        self.assertEqual((engine.task["risk"], engine.task["repairs"]), ("high", 0))
        self.assertFalse(held["recovery"]["replan"])
        self.assertNotIn("replan", decision_document(engine.state)["actions"])
        before = len(engine.reasoning.calls)
        with self.assertRaisesRegex(Closed, "ceiling"):
            action(engine.root, "replan")
        self.assertEqual(engine.tick()["status"], "BLOCKED_POLICY")
        self.assertEqual(len(engine.reasoning.calls), before)
        self.assertEqual(action(engine.root, "cancel")["status"], "CANCELLED")

    def test_upgrade_preserves_above_ceiling_risk_before_discovery(self):
        engine = self.start(risk="high", phase="architect")
        self.assertEqual(self.drive(engine)["status"], "BLOCKED_POLICY")
        before = len(engine.reasoning.calls)
        action(engine.root, "pause")
        upgrade(engine.root, suspend=True)
        action(engine.root, "continue")
        engine = Controller(engine.root, reasoning=engine.reasoning)
        held = engine.tick()
        self.assertEqual(held["status"], "BLOCKED_POLICY")
        self.assertFalse(held["recovery"]["replan"])
        self.assertNotIn("replan", decision_document(engine.state)["actions"])
        self.assertEqual(len(engine.reasoning.calls), before)
