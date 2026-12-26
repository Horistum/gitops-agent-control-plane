"""Regression obligations across item, branch and verifier boundaries."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from control_plane_core import CoreError
from agent_runtime.actions import action
from agent_runtime.controller import Controller
from agent_runtime.decisions import decision_document
from agent_runtime.io import Closed, digest
from agent_runtime.retained import needs_integration, require_integration, undocumented
from runtime_support import InProcessProvider, build_product, goal, policy


class RetainedEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.product = self.root / "product"
        build_product(self.product, two=True)

    def start(self, transform=None, spec=None):
        config = policy(self.product)
        config.update(adaptive_agent_graph=True, challenge=False)
        self.engine = Controller.start(self.root / "run", config, spec or goal(two=True), trusted_local=True)
        self.engine.reasoning = InProcessProvider(transform)
        self.repo = self.engine.repo

    def drive(self, *, completed=None, phase=None):
        for _ in range(90):
            result = self.engine.tick()
            if result["status"] != "RUNNING":
                self.assertIsNone(completed, result)
                return result
            if len(result["completed"]) == completed and result["phase"] == phase:
                return result
        self.fail("Runtime did not converge")

    def advance_main(self, updates):
        before = self.repo.resolve("main")
        edits = [{"path": path, "delete": False, "content": content,
                  "expected_sha256": digest(self.repo.read(before, path))}
                 for path, content in updates.items()]
        moved = self.repo.commit(before, edits, "upstream", allowed=list(updates), protected=[])
        self.repo.text("update-ref", "refs/heads/main", moved, before)
        return moved

    def assert_blocked(self, expected, before, *, status="BLOCKED_POLICY"):
        result = self.drive()
        self.assertEqual(result["status"], status, result)
        self.assertIn(expected, result["reason"])
        self.assertEqual(self.repo.resolve("main"), before)
        self.assertNotIn("goal_evidence", self.engine.state)

    def test_skip_on_new_base_cannot_mask_reverted_behavior(self):
        def conditional(payload, proposal, _):
            if payload["phase"] == "tester" and payload["task"]["id"] == "TASK-1":
                edit = proposal["edits"][0]
                edit["content"] = "from pathlib import Path\n" + edit["content"].replace(
                    "    def test_value(self):",
                    '    @unittest.skipIf(Path("README.md").read_text().startswith("Disabled"), "off")\n'
                    '    def test_value(self):')

        self.start(conditional)
        self.drive(completed=1, phase="reconcile")
        before = self.advance_main({"README.md": "Disabled\n", "app.py": (self.product / "app.py").read_text()})
        self.assert_blocked("TASK1:test_value", before)
        self.assertEqual(self.engine.task["resume_phase"], "baseline")
        self.assertEqual(self.engine.state["completed"], ["TASK-1"])
        self.assertNotEqual(self.engine.state["criteria_head"], before)

    def test_edited_frozen_file_is_rejected_before_publication_even_after_base_refresh(self):
        self.start()
        self.drive(completed=1, phase="publish")
        edit = self.engine.state["archive"][0]["frozen_tests"]["edits"][0]
        before = self.advance_main({edit["path"]: edit["content"] + "# Clarify expectation\n"})
        self.assert_blocked("frozen assertion changed", before)
        self.assertEqual(self.engine.task["resume_phase"], "baseline")
        self.assertNotIn("merge_sha", self.engine.task)

    def test_removed_unbound_baseline_test_also_blocks_completion(self):
        self.start()
        self.drive(completed=1, phase="reconcile")
        old = (self.product / "tests/test_base.py").read_text()
        before = self.advance_main({"tests/test_base.py": old.replace("test_positive", "test_renamed")})
        self.assert_blocked("Baseline:test_positive", before)

    def test_empty_documentation_on_new_base_blocks_before_next_implementation(self):
        spec = goal(two=True)
        spec["items"][0].update(context=["README.md"], acceptance=[
            {"id": "AC-1", "text": "Describe value()", "kind": "documentation",
             "paths": ["README.md"], "targets": []}])

        def documents(payload, proposal, _):
            if payload["task"].get("id") != "TASK-1":
                return
            if payload["phase"] == "test_design":
                proposal["scenarios"] = []
            if payload["phase"] == "developer":
                proposal["edits"][0]["content"] = "value() returns a positive integer.\n"
            if payload["phase"] == "tester":
                proposal.update(edits=[], bindings=[])

        self.start(documents, spec)
        self.drive(completed=1, phase="reconcile")
        before = self.advance_main({"README.md": "  \n"})
        self.assert_blocked("documentation disappeared", before)
        self.assertEqual(self.engine.task["resume_phase"], "baseline")

    def test_documentation_counts_only_when_the_item_has_changed_it(self):
        self.start()
        base = self.repo.resolve("main")
        head = self.advance_main({"README.md": "New words\n"})
        self.assertEqual(undocumented(self.repo, base, head, ["README.md", "app.py"]), ["app.py"])

    def test_equal_content_does_not_replace_the_verified_merge(self):
        self.start()
        self.drive(completed=1, phase="reconcile")
        first = self.engine.state["archive"][0]
        rewritten = self.repo._commit_tree(self.repo.text("rev-parse", "main^{tree}"), [first["base"]], "rewritten")
        self.repo.text("update-ref", "refs/heads/main", rewritten)
        self.assert_blocked(f"does not contain its verified merge {first['merge_sha']}", rewritten)

    def test_completion_checks_the_archived_proof_again(self):
        self.start()
        self.drive(completed=2, phase="reconcile")
        archive = self.engine.state["archive"]
        archive[0] = {**archive[0], "obligations": {"complete": False}}
        self.engine.store.save()
        self.assert_blocked("missing or stale completion proof", self.repo.resolve("main"))

    def test_unrelated_base_change_preserves_regressions_and_rebinds_results(self):
        self.start()
        self.drive(completed=1, phase="reconcile")
        self.advance_main({"README.md": "Additional instructions\n"})
        self.engine = Controller(self.engine.root, reasoning=InProcessProvider())
        self.assertEqual(self.drive()["status"], "COMPLETED")
        self.assertEqual(self.engine.state["criteria_head"], self.repo.resolve("main"))

    def test_stale_candidate_cannot_be_merged_even_if_review_already_passed(self):
        self.start()
        self.drive(completed=1, phase="merge")
        before = self.repo.resolve("main")
        junit = self.engine.task["candidate_evidence"]["junit"]
        junit["executed_identities"].remove("TASK1:test_value")
        self.engine.store.save()
        self.assert_blocked("TASK1:test_value", before)

    def test_passing_regression_cannot_be_relabelled_as_a_new_negative_control(self):
        self.start()
        self.drive(completed=1, phase="independent_baseline")
        self.engine.task["proposed_tests"]["bindings"][0]["test_id"] = "TASK1:test_value"
        self.engine.store.save()
        observe = self.engine.verification.observe

        def mislabeled(*args, **kwargs):
            receipt = observe(*args, **kwargs)
            receipt["junit"]["failed_identities"] = ["TASK1:test_value"]
            return receipt

        with patch.object(self.engine.verification, "observe", mislabeled):
            self.assertEqual(self.engine.tick()["phase"], "tester")
        self.assertIsNone(self.engine.task["frozen_tests"])

    def test_final_branch_movement_does_not_inherit_the_last_observation(self):
        self.start()
        self.drive(completed=2, phase="reconcile")
        observed = self.engine.state["criteria_head"]
        before = self.advance_main({"app.py": (self.product / "app.py").read_text()})
        self.assert_blocked(f"Base branch moved to {before}, and the goal is not confirmed there", before,
                            status="WAITING_EXTERNAL")
        self.assertEqual(self.engine.state["criteria_head"], observed)
        self.assertNotIn("replan", decision_document(self.engine.state)["actions"])
        with self.assertRaisesRegex(Closed, "Merged work"):
            action(self.engine.root, "replan")

    def test_final_branch_movement_is_observed_once_and_completes_for_the_new_tip(self):
        self.start()
        self.drive(completed=2, phase="reconcile")
        calls, observe = len(self.engine.reasoning.calls), self.engine.verification.observe
        moved = self.advance_main({"README.md": "Additional instructions\n"})
        with patch.object(self.engine.verification, "observe", side_effect=observe) as observation:
            self.assertEqual(self.drive()["status"], "COMPLETED")
        self.assertEqual([call.args[1] for call in observation.call_args_list], [moved])
        self.assertEqual(self.engine.state["criteria_head"], moved)
        self.assertEqual(len(self.engine.reasoning.calls), calls)

    def test_an_observation_that_cannot_be_judged_does_not_confirm_the_tip(self):
        self.start()
        self.drive(completed=2, phase="reconcile")
        moved = self.advance_main({"README.md": "Additional instructions\n"})
        problem = "Malformed external process observation"
        with patch.object(self.engine.verification, "observe", side_effect=CoreError(problem)):
            self.assert_blocked(problem, moved, status="WAITING_EXTERNAL")
        self.assertIsNone(decision_document(self.engine.state)["verification_recovery"]["receipt"])
        self.assertEqual(self.drive()["status"], "COMPLETED")

    def test_postmerge_skip_never_advances_criteria_or_completed_ledger(self):
        self.start()
        self.drive(completed=1, phase="postmerge")
        before = self.repo.resolve("main")
        prior = self.engine.state["criteria_head"]
        observe = self.engine.verification.observe

        def skipped(*args, **kwargs):
            receipt = observe(*args, **kwargs)
            receipt["junit"]["executed_identities"].remove("TASK1:test_value")
            receipt["junit"]["skipped_identities"].append("TASK1:test_value")
            return receipt

        with patch.object(self.engine.verification, "observe", skipped):
            self.assert_blocked("Merged commit failed independent verification", before, status="FAILED")
        self.assertEqual(self.engine.task["resume_phase"], "postmerge")
        decision = decision_document(self.engine.state)
        self.assertNotIn("replan", decision["actions"])
        self.assertIn("reverify", decision["actions"])
        with self.assertRaisesRegex(Closed, "Merged work"):
            action(self.engine.root, "replan")
        self.assertEqual(self.engine.task["merge_sha"], before)
        self.assertEqual(self.engine.state["criteria_head"], prior)
        self.assertEqual(self.engine.state["completed"], ["TASK-1"])
        # The skip was an external cause. The same merge can prove itself in a new observation.
        action(self.engine.root, "reverify", decision["reverification_binding"])
        self.assertEqual(self.drive()["status"], "COMPLETED")

    def test_completed_integration_obligation_applies_to_subsequent_items_only(self):
        spec = goal(two=True)
        spec["items"][0]["acceptance"].append({
            "id": "CI", "text": "Test integration", "kind": "ci", "paths": [], "targets": ["integration"]})
        engine = SimpleNamespace(state={"completed": []}, goal=spec, task={"id": "TASK-2"})
        self.assertFalse(needs_integration(engine))
        engine.state["completed"] = ["TASK-1"]
        self.assertTrue(needs_integration(engine))

    def test_integration_receipt_must_still_cover_earlier_tests_at_merge(self):
        self.start()
        self.drive(completed=1, phase="merge")
        task = self.engine.task
        integration = self.repo._commit_tree(self.repo.text("rev-parse", task["head"] + "^{tree}"),
                                             [task["base"], task["head"]], "integration")
        task["integration_evidence"] = self.engine.verification.observe(
            self.repo, integration, task["base"], task["spec_hash"], cases=True)
        require_integration(self.engine)
        task["integration_evidence"]["junit"]["executed_identities"].remove("TASK1:test_value")
        with self.assertRaisesRegex(Closed, "TASK1:test_value"):
            require_integration(self.engine)
