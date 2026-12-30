"""A single project launch supervises work through review and verified delivery."""
import json
import shutil
import unittest
from unittest.mock import patch

from agent_runtime.io import locked
from agent_runtime.project_supervisor import _ProjectService, check_background
from agent_runtime.store import Store
from agent_runtime.supervisor import supervise
import test_project_cli as fixtures


@unittest.skipUnless(shutil.which("git"), "Needs a temporary Git repository")
class ProjectBackgroundTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.ProjectTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.isolated_test_peer()
        self.invoke = self.case.invoke
        self.invoke(*self.case.setup, "--tokens", "600000")

    def test_incompatible_flags_rejected_before_authorization_and_no_worker_for_preview(self):
        with patch("agent_runtime.project_cli.start_background") as launch:
            for command in (("run", "Return two"), ("resume",)):
                for flag in ("--one", "--review-code"):
                    with self.subTest(command=command, flag=flag):
                        message = self.invoke(*command, "--background", flag, expected=2)
                        self.assertIn("cannot be combined", message)
            preview = self.invoke("run", "Return two", "--dry-run", "--background")
            self.assertIn("Background supervision", preview)
            self.assertIn("No action", self.invoke("run", "Return two", "--background"))
            self.assertFalse(self.case.project.current.exists())
            launch.assert_not_called()

    def test_driver_lock_excludes_foreground_and_resume_does_not_duplicate_a_call(self):
        self.invoke("run", "Return two", "--one", answer="run", expected=2)
        root = self.case.project.root()
        with locked(root / "project-driver"):
            self.assertIn("Another writer", self.invoke("resume", expected=2))
        with patch("agent_runtime.project_cli.start_background", return_value=123) as launch:
            self.assertIn("PID 123", self.invoke("resume", "--background"))
            launch.assert_called_once_with(root)
        self.assertEqual(Store(root).state["model_calls"], 1)

    def test_supervisor_waits_for_exact_consent_and_finishes_without_another_resume(self):
        original = self.case.git("rev-parse", "HEAD")
        with patch("agent_runtime.project_cli.start_background", return_value=123) as launch:
            output = self.invoke("run", "Return two", "--background", answer="run")
            root = self.case.project.root()
            launch.assert_called_once_with(root)
        self.assertIn(root.name, output)
        worker = _ProjectService(root, check_background(root))
        reviews = []

        def observe():
            status = self.invoke("status")
            self.assertIn("eligible work advances automatically", status)
            self.assertIn("agentctl pause", status)
            self.assertNotIn("agentctl resume", status)
            self.assertIn("already active", self.invoke("resume", expected=2))

        def owner(_):
            status = json.loads(self.invoke("status", "--json"))
            self.assertEqual(status["status"], "NEEDS_DECISION")
            reviews.append((status["head"], status["revision"], status["model_calls"], tick.call_count))
            self.assertIn("return 2", self.invoke("diff"))
            if len(reviews) == 1:
                self.assertIn("No action", self.invoke("approve", answer="yes"))
            else:
                self.assertEqual(reviews[0], reviews[1])
                decision = self.invoke("approve", "--full", answer="approve")
                self.assertIn("Supervisor active", decision)
                self.assertNotIn("agentctl resume", decision)

        with patch.object(worker, "tick", wraps=worker.tick) as tick:
            final = supervise(root, service=worker, wait=owner, ready=observe, idle_on_hold=True, max_ticks=40)
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(len(reviews), 2)
        self.assertEqual(final["model_calls"], reviews[0][2])
        self.assertLess(tick.call_count, 40)
        self.assertIn("Verified local merge", self.invoke("status"))
        self.assertEqual(original, self.case.git("rev-parse", "HEAD"))
