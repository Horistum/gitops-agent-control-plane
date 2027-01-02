"""Foreground owner control and stop-only requests across a busy project tick."""
from contextlib import redirect_stdout
from io import StringIO
import shutil
import unittest
from unittest.mock import patch

from agent_runtime.io import Closed, NotDispatched, atomic_json, locked
from agent_runtime.project_pause import PAUSE_FILE, apply_pause
from agent_runtime.service import RunService
from agent_runtime.store import Store
from agent_runtime.supervisor import supervise
from agent_runtime.terminal_review import decide
import test_project_cli


@unittest.skipUnless(shutil.which("git"), "Local project setup requires Git")
class ProjectControlTests(unittest.TestCase):
    def setUp(self):
        fixture = test_project_cli.ProjectTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.isolated_test_peer()
        fixture.invoke(*fixture.setup)
        _, head, policy, goal, _ = fixture.project.inputs("Return two")
        self.engine = fixture.project.start(policy, goal, head)
        self.root = self.engine.root
        self.service = RunService(self.root)
        self.invoke = fixture.invoke
        self.send = self.enterContext(patch("agent_runtime.reasoning.run"))
        self.addCleanup(self.send.assert_not_called)

    def test_explicit_pause_needs_no_prompt_and_continue_requires_exact_consent(self):
        before = self.service.decision()
        with patch("builtins.input") as ask, redirect_stdout(StringIO()):
            self.assertEqual(decide(self.root, "pause"), 0)
            ask.assert_not_called()
        paused = self.service.decision()
        self.assertTrue(paused["paused"])
        self.assertEqual(paused["recent_actions"][-1]["decision_hash"], before["decision_hash"])
        self.assertTrue(self.engine.tick()["paused"])
        self.assertIn("Already paused", self.invoke("pause"))
        for answer in ("", "yes", "approve", "retry-effect"):
            self.assertIn("No action", self.invoke("continue", answer=answer))
            self.assertEqual(self.service.decision(), paused)
        self.assertIn("agentctl resume", self.invoke("continue", answer="continue"))
        resumed = self.service.decision()
        self.assertFalse(resumed["paused"])
        self.assertEqual(resumed["recent_actions"][-1]["decision_hash"], paused["decision_hash"])
        self.assertEqual([a["action"] for a in resumed["recent_actions"]], ["pause", "continue"])
        self.assertEqual(self.service.status()["model_calls"], 0)
        self.invoke("continue", answer="continue", expected=2)

    def test_supervisor_warns_about_cost_and_never_prompts_to_launch_a_second_driver(self):
        self.invoke("pause")
        with patch("agent_runtime.project_supervisor.supervisor_active", return_value=True):
            output = self.invoke("continue", answer="continue")
        self.assertIn("additional charges", output)
        self.assertIn("agentctl status", output)
        self.assertNotIn("agentctl resume", output)

    def test_supervisor_starting_during_input_requires_new_confirmation(self):
        self.invoke("pause")
        with patch("agent_runtime.project_supervisor.supervisor_active", side_effect=[False, True]):
            self.assertIn("Supervisor started", self.invoke("continue", answer="continue", expected=2))
        self.assertTrue(self.service.status()["paused"])

    def test_busy_supervisor_consumes_only_a_pause_and_stale_marker_cannot_override_continue(self):
        marker = self.root / PAUSE_FILE
        with locked(self.root), locked(self.root / "supervisor"):
            self.assertIn("Pause requested", self.invoke("pause"))
            self.assertTrue(apply_pause(self.root))
            self.assertFalse(self.service.status()["paused"])
        self.assertEqual(marker.stat().st_mode & 0o077, 0)
        original = marker.read_bytes()
        observed = supervise(self.root, max_ticks=1, wait=lambda _: None)
        self.assertTrue(observed["paused"])
        self.assertEqual(observed["model_calls"], 0)
        self.assertFalse(marker.exists())
        self.invoke("continue", answer="continue")
        marker.write_bytes(original)  # Simulate a crash after a durable pause and before queue cleanup.
        self.assertFalse(apply_pause(self.root))
        self.assertFalse(self.service.status()["paused"])
        self.assertEqual(len(self.service.decision()["recent_actions"]), 2)

    def test_unsupported_marker_and_foreground_busy_cannot_claim_a_pause(self):
        marker = self.root / PAUSE_FILE
        with locked(self.root):
            self.assertIn("not recorded", self.invoke("pause", expected=2))
            self.assertFalse(marker.exists())
        atomic_json(marker, {"run_id": "wrong", "action": "approve"})
        self.assertFalse(apply_pause(self.root))
        self.assertFalse(self.service.status()["paused"])
        self.assertFalse(self.service.decision()["recent_actions"])

    def test_pause_and_continue_leave_unknown_effect_and_cost_untouched(self):
        with patch.object(self.engine.reasoning, "execute", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.engine.tick()
        self.assertEqual(self.engine.tick()["status"], "BLOCKED_POLICY")
        before = self.service.decision()
        self.invoke("pause")
        self.invoke("continue", answer="continue")
        after = self.service.decision()
        for key in ("pending_effect", "status", "diagnostic", "phase", "binding"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(self.service.usage()["unknown_outcomes"], 1)
        with patch("agent_runtime.project_supervisor.supervisor_active", return_value=True):
            output = self.invoke("retry", answer="retry-effect")
        self.assertIn("additional charges", output)
        self.assertNotIn("agentctl resume", output)
        self.assertEqual(self.service.usage()["unknown_outcomes"], 1)

    def test_continue_cannot_renew_exhausted_technical_attempts(self):
        now = 100
        self.engine.clock = lambda: now
        with patch.object(self.engine.reasoning, "execute", side_effect=NotDispatched("spawn")):
            for _ in range(7):
                status = self.engine.tick()
                now = self.engine.state["technical_recovery"]["next_attempt"]
        self.assertEqual(status["diagnostic"]["code"], "TECHNICAL_RETRY_EXHAUSTED")
        self.invoke("pause")
        before = self.service.decision()
        hint = self.invoke("status")
        self.assertIn("Next: agentctl retry", hint)
        self.assertNotIn("agentctl continue", hint)
        self.assertIn("agentctl retry", self.invoke("continue", answer="continue", expected=2))
        self.assertEqual(self.service.decision(), before)
        self.assertIn("Recorded continue", self.invoke("retry", answer="continue"))
        self.assertEqual(self.service.decision()["pending_effect"], before["pending_effect"])

    def test_modified_authority_is_rejected_before_pause(self):
        state = Store(self.root).state
        state["policy"]["limits"]["model_calls"] += 1
        atomic_json(self.root / "state.json", state)
        with self.assertRaises(Closed):
            decide(self.root, "pause")
        self.assertFalse(Store(self.root).state["paused"])
