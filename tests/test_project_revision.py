"""Owner corrections on disposable Git candidates, with no live provider."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.context import role_view
from agent_runtime.controller import Controller
from agent_runtime.cooldown import COOLDOWN_FILE, Cooldown
from agent_runtime.io import Closed, Unavailable
from agent_runtime.project_revision import can_revise, revise
from agent_runtime.service import RunService
from agent_runtime.store import Store
from runtime_support import build_product, goal, policy, InProcessProvider


NOTE = "Preserve the existing public interface and explain the correction."


class ProjectRevisionTests(unittest.TestCase):
    def start(self, *, risk="low", limit=20, repairs=2, codex=False):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name)
        build_product(home / "product")
        config, target = policy(home / "product"), goal(approval=True)
        config.update(adaptive_agent_graph=True, challenge=False)
        config["limits"].update(model_calls=limit, repairs=repairs,
                                tokens=dict(total=600000, limits={}, overhead=10000, output_reserve=2000))
        target["items"][0]["risk"] = risk
        self.root = home / "run"
        if codex:
            config["reasoning"].update(kind="codex", codex_home=str(home))
        with patch("agent_runtime.reasoning.Reasoning.preflight"):
            self.engine = Controller.start(self.root, config, target, trusted_local=True)
        self.engine.reasoning = InProcessProvider()
        self.service = RunService(self.root)

    def advance(self, status="NEEDS_DECISION", *, phase=None):
        for _ in range(50):
            result = self.engine.tick()
            if result["status"] != "RUNNING" or result["phase"] == phase:
                self.assertEqual(result["status"], status, result)
                return self.service.decision()
        self.fail("Run failed to converge")

    def confirm(self, response="revise", feedback=NOTE):
        with patch("builtins.input", side_effect=[response]) as prompt, redirect_stdout(StringIO()) as out:
            self.assertEqual(revise(self.root, feedback), 0)
        return out.getvalue() + prompt.call_args.args[0]

    def test_owner_revision_keeps_tests_and_repeats_release_gates(self):
        self.start(risk="medium", repairs=1)
        prior = self.advance()
        before = Store(self.root).state
        task = before["task"]
        receipts = {p: p.read_bytes() for p in (self.root / "receipts").glob("*.json")}
        count = len(self.engine.reasoning.calls)
        output = self.confirm()
        self.assertIn(prior["head"], output)
        self.assertIn(NOTE, output)
        current = Store(self.root).state
        self.assertEqual(len(self.engine.reasoning.calls), count)
        self.assertEqual(current["status"], "RUNNING")
        self.assertEqual(current["phase"], "developer")
        for key in ("run_id", "policy_hash", "model_calls", "attempts", "receipts"):
            self.assertEqual(before[key], current[key])
        self.assertEqual(current["effect_epoch"], before["effect_epoch"] + 1)
        revised = current["task"]
        self.assertEqual(revised["repairs"], 1)
        for key in ("attempt", "head", "working_set", "risk", "frozen_tests", "baseline"):
            self.assertEqual(task[key], revised[key])
        for key in ("candidate_evidence", "independent_baseline", "approval", "approval_required",
                    "approval_purpose", "integration_obligations", "acceptance", "obligations"):
            self.assertNotIn(key, revised)
        for role in ("reviewer", "architect_accept"):
            self.assertNotIn(role, revised["role_results"])
        action = current["human_actions"][-1]
        self.assertEqual(action["before"]["head"], prior["head"])
        self.assertEqual(action["reason"], NOTE)
        self.assertEqual(action["decision_hash"], prior["decision_hash"])
        with self.assertRaises(Closed):
            self.service.approve(prior["binding"], prior["decision_hash"])

        # Restart on the exact same run without allowing a fresh tester proposal.
        self.engine = Controller(self.root, reasoning=InProcessProvider())
        decision = self.advance()
        self.assertNotEqual(decision["head"], prior["head"])
        calls = self.engine.reasoning.calls
        self.assertEqual([p["phase"] for p in calls], ["developer", "reviewer", "architect_accept"])
        self.assertEqual(calls[0]["task"]["feedback"][-1]["detail"], NOTE)
        self.assertNotIn(NOTE, str(calls[1]["task"]["feedback"]))
        self.assertEqual(decision["evidence"]["candidate_evidence"]["head"], decision["head"])
        self.assertEqual(self.engine.task["frozen_tests"], task["frozen_tests"])
        self.assertFalse(can_revise(self.engine.state))
        with self.assertRaisesRegex(Closed, "Repair budget"):
            self.confirm()
        with self.assertRaises(Closed):
            self.service.approve(prior["binding"], decision["decision_hash"])
        self.service.approve(decision["binding"], decision["decision_hash"])
        self.assertTrue(self.advance("COMPLETED")["merge_sha"])
        for path, data in receipts.items():
            self.assertEqual(path.read_bytes(), data)
        with self.assertRaises(Closed):
            self.confirm()

    def test_approve_then_retract_before_merge_and_keep_high_risk_plan(self):
        self.start(risk="high")
        plan = self.advance()
        self.assertEqual(plan["approval_purpose"], "work-plan")
        with self.assertRaises(Closed):
            self.confirm()
        self.service.approve_work(plan["binding"], plan["decision_hash"])
        candidate = self.advance()
        self.service.approve(candidate["binding"], candidate["decision_hash"])
        self.confirm()
        changed = Store(self.root).state
        self.assertNotIn("approval", changed["task"])
        self.assertEqual(changed["task"]["work_approval"], plan["binding"])
        self.assertEqual(self.advance()["approval_purpose"], "candidate-merge")

    def test_lost_tester_requires_separate_consent_and_retains_charges(self):
        self.start(codex=True)
        self.advance("RUNNING", phase="tester")
        with patch.object(self.engine.reasoning, "execute", side_effect=Unavailable("response lost")):
            before = self.advance("BLOCKED_POLICY")
        self.assertEqual(before["diagnostic"]["code"], "MODEL_OUTCOME_UNKNOWN")
        initial = self.service.usage()
        self.assertTrue(can_revise(self.engine.state, self.root))
        output = self.confirm("revise")
        for text in ("revise-effect", "already have been charged", before["pending_effect"], "No action"):
            self.assertIn(text, output)
        self.assertEqual(before, self.service.decision())
        timer = Cooldown(self.root / COOLDOWN_FILE)
        timer.failed({"category": "RATE_LIMIT"})
        self.assertFalse(can_revise(self.engine.state, self.root))
        with self.assertRaisesRegex(Closed, "cooldown"):
            self.confirm("revise-effect")
        self.assertEqual(before, self.service.decision())
        timer.success()
        with patch("agent_runtime.reasoning.run") as dispatch:
            self.confirm("revise-effect")
            dispatch.assert_not_called()
        result = self.service.usage()
        for key in ("reserved_calls", "unknown_outcomes", "recorded_calls", "token_budget"):
            self.assertEqual(initial[key], result[key])
        self.assertTrue(result["uncertain_calls"][0]["abandoned"])
        self.assertEqual(result["uncertain_calls"][0]["effect_id"], before["pending_effect"])
        current = self.service.decision()
        self.assertEqual(current["phase"], "developer")
        self.assertIsNone(current["pending_effect"])
        self.assertEqual(self.advance()["approval_purpose"], "candidate-merge")

    def test_late_receipt_requires_reconciliation_even_after_confirmation(self):
        self.start()
        self.advance("RUNNING", phase="tester")
        with patch.object(self.engine.reasoning, "execute", side_effect=Unavailable("response lost")):
            prior = self.advance("BLOCKED_POLICY")
        receipt = self.root / "receipts" / (prior["pending_effect"] + ".json")

        def arrived(prompt):
            receipt.touch()
            return "revise-effect"

        with patch("builtins.input", side_effect=arrived), redirect_stdout(StringIO()):
            with self.assertRaisesRegex(Closed, "[Rr]econcile"):
                revise(self.root, NOTE)
        self.assertEqual(prior, self.service.decision())
        self.assertFalse(can_revise(Store(self.root).state, self.root))

    def test_failed_candidate_verification_can_be_corrected_without_waiving_tests(self):
        self.start()
        self.advance("RUNNING", phase="verify")
        observe = self.engine.verification.observe

        def failed(*args, **kwargs):
            result = observe(*args, **kwargs)
            result["passed"] = False
            result["junit"]["error_identities"] = ["external.test:runner"]
            return result

        with patch.object(self.engine.verification, "observe", side_effect=failed):
            failed = self.advance("FAILED")
        self.assertTrue(failed["reverification_binding"])
        self.confirm()
        self.assertFalse(self.service.decision()["reverification_binding"])
        self.assertEqual(self.advance()["approval_purpose"], "candidate-merge")
        self.assertTrue(self.engine.task["verification_recovery_history"])

    def test_blocked_reviewer_must_review_the_new_candidate(self):
        self.start()
        self.advance("RUNNING", phase="reviewer")

        def block(payload, result, _):
            self.assertEqual(payload["phase"], "reviewer")
            result["verdict"] = "blocked"

        self.engine.reasoning = InProcessProvider(block)
        blocked = self.advance("FAILED")
        self.assertIn("reviewer", blocked["reviews"])
        self.confirm()
        self.engine.reasoning = InProcessProvider()
        revised = self.advance()
        self.assertEqual(revised["reviews"]["reviewer"]["verdict"], "ready")
        self.assertNotEqual(blocked["head"], revised["head"])

    def test_feedback_is_bounded_stale_safe_and_survives_context_requests(self):
        self.start()
        before = self.advance("RUNNING", phase="tester")
        for text in ("", " ", "a" * 1001, "control\x1b"):
            with self.assertRaises(Closed):
                self.confirm(feedback=text)
        for reply in ("", "yes", "approve", "revise-effect", EOFError(), KeyboardInterrupt()):
            self.assertIn("No action", self.confirm(reply))
        self.assertEqual(self.service.decision(), before)

        def newer_checkpoint(prompt):
            Store(self.root).save()
            return "revise"

        with patch("builtins.input", side_effect=newer_checkpoint), redirect_stdout(StringIO()):
            with self.assertRaisesRegex(Closed, "changed"):
                revise(self.root, NOTE)
        self.assertEqual(self.service.status()["phase"], "tester")
        self.confirm()
        task = Store(self.root).state["task"]
        task["feedback"] += [{"phase": "developer", "kind": "protocol"}] * 4
        self.assertIn(NOTE, str(role_view(task, "developer")["feedback"]))
        self.assertNotIn(NOTE, str(role_view(task, "tester")["feedback"]))

    def test_insufficient_model_budget_preserves_the_original_decision(self):
        self.start(limit=6)
        before = self.advance()
        with self.assertRaisesRegex(Closed, "at least 2 model calls"):
            self.confirm()
        self.assertEqual(before, self.service.decision())

    def test_branch_change_while_prompting_refuses_revision(self):
        self.start()
        before = self.advance()

        def move(prompt):
            self.engine.repo.text("update-ref", "refs/heads/main", before["head"])
            return "revise"

        with patch("builtins.input", side_effect=move), redirect_stdout(StringIO()):
            with self.assertRaisesRegex(Closed, "base branch"):
                revise(self.root, NOTE)
        self.assertEqual(before, self.service.decision())
