"""Owner rehearsal through the checkout CLI, including an explicit deferred decision."""
import json
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest

from agent_pilot import cli as pilot
from agent_runtime.controller import Controller, replan_feedback
from agent_runtime.io import Closed
from agent_runtime.service import RunService
from control_plane_core import fingerprint

CLI = pilot.ROOT / "scripts" / "agentctl"


class PilotReviewTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="owner review ")
        self.addCleanup(work.cleanup)
        self.dest = Path(work.name) / "trial"
        self.state = self.dest / "review"

    def review(self, text, expected=0):
        proc = subprocess.run([CLI, "pilot", "--review", "--keep", self.dest], input=text, text=True,
                              capture_output=True, timeout=120)
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        self.assertIn("BLOCKED_POLICY", proc.stdout)
        self.assertIn("NEEDS_DECISION", proc.stdout)
        self.assertIn("diff --git a/replicas.py", proc.stdout)
        self.assertIn("test_explicit_zero", proc.stdout)
        return proc.stdout

    def test_approval_is_bound_to_corrected_candidate_and_history(self):
        output = self.review("yes\napprove\n")
        self.assertIn("No action taken", output)
        self.assertIn("COMPLETED", output)
        service = RunService(self.state)
        decision = service.decision()
        self.assertTrue(decision["archived"])
        self.assertFalse(decision["approvable"])
        self.assertNotIn("cancel", decision["actions"])
        self.assertEqual(decision["attempt"], 2)
        self.assertEqual(service.usage()["reserved_calls"], 8)
        self.assertTrue(decision["evidence"]["postmerge_evidence"]["passed"])
        self.assertEqual([a["status"] for a in service.explain()["attempts"]], ["RETIRED", "COMPLETED"])
        run = Controller(self.state)
        first, corrected = run.state["archive"]
        self.assertEqual(first["base"], first["head"])
        self.assertEqual(first["rejected_edit"]["path"], pilot.PRODUCTION)
        self.assertEqual(corrected["feedback"][0]["kind"], "previous_edit_rejected")
        self.assertNotIn("content", corrected["feedback"][0])
        self.assertEqual(run.repo.parents(decision["merge_sha"]), [decision["base"], decision["head"]])

    def test_rejection_does_not_move_main(self):
        self.assertIn("CANCELLED", self.review("reject\n"))
        run = Controller(self.state)
        self.assertEqual(run.state["status"], "CANCELLED")
        self.assertEqual(run.repo.resolve("main"), run.state["base"])
        self.assertFalse(run.state["completed"])

    def test_eof_does_not_approve_and_explicit_later_approval_can_finish(self):
        output = self.review("", expected=2)
        self.assertIn("./scripts/agentctl run explain", output)
        service = RunService(self.state)
        decision = service.decision()
        self.assertIn("approve", decision["actions"])
        self.assertEqual(decision["base"], service.status()["product"]["base_ref_sha"])
        self.assertIsNone(service.status()["merge_sha"])
        service.approve(decision["binding"], decision["decision_hash"])
        result = subprocess.run([CLI, "run", "resume", "--state", self.state],
                                check=True, timeout=120, text=True, capture_output=True)
        self.assertEqual(json.loads(result.stdout.splitlines()[-1])["status"], "COMPLETED")

    def test_replan_preserves_the_test_but_invalidates_old_owner_commands(self):
        self.review("", expected=2)
        service = RunService(self.state)
        report = service.explain()
        old = report["decision"]
        commands = {row["id"]: shlex.split(row["command"])[1:] for row in report["actions"]}
        frozen = Controller(self.state).task["frozen_tests"]
        subprocess.run([CLI, "run", *commands["replan"]], capture_output=True, check=True, timeout=30)
        pending = pilot.advance(Controller.resume(self.state))
        current = service.decision()
        self.assertEqual(current["status"], "NEEDS_DECISION")
        self.assertEqual(current["attempt"], 3)
        self.assertEqual(pending.task["frozen_tests"], frozen)
        self.assertNotIn("replan", current["actions"])
        self.assertEqual(service.usage()["reserved_calls"], 12)
        for action in ("replan", "cancel"):
            result = subprocess.run([CLI, "run", *commands[action]], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 2)
            self.assertIn("Displayed decision changed", result.stderr)
        with self.assertRaisesRegex(Closed, "Displayed decision changed"):
            service.approve(old["binding"], old["decision_hash"])
        self.assertEqual(current, service.decision())
        service.approve(current["binding"], current["decision_hash"])
        pilot.verify_merge(pilot.advance(Controller.resume(self.state)), old["base"])

    def test_feedback_is_scoped_to_the_same_revision_item_and_specification(self):
        item = {"id": "ONE", "description": "change"}
        row = {"id": item["id"], "phase": "cancelled", "base": "same", "spec_hash": fingerprint(item),
               "rejected_edit": {"path": "config/example.yml", "constraint": "path authority", "role": "developer"}}
        state = {"archive": [row]}
        self.assertEqual(replan_feedback(state, item, "same")[0]["path"], "config/example.yml")
        self.assertFalse(replan_feedback(state, item, "new"))
        self.assertFalse(replan_feedback(state, {**item, "id": "TWO"}, "same"))
        self.assertFalse(replan_feedback(state, {**item, "description": "new"}, "same"))
        self.assertFalse(replan_feedback({"archive": [row, {"id": "ONE"}]}, item, "same"))
