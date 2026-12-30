"""Owner decisions against real, disposable local Git runs with no live model."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.controller import Controller
from agent_runtime.io import Closed, NotDispatched, Unavailable
from agent_runtime.service import RunService
from agent_runtime.store import Store, authority_hash
from agent_runtime.terminal_review import decide, show_diff
from runtime_support import InProcessProvider, build_product, goal, policy


class TerminalReviewTests(unittest.TestCase):
    def start(self, *, risk="low", transform=None, limit=20):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        build_product(home / "product")
        config, target = policy(home / "product"), goal(approval=True)
        config["limits"]["model_calls"] = limit
        config.update(adaptive_agent_graph=True, challenge=False)
        target["items"][0]["risk"] = risk
        self.root = home / "run"
        self.engine = Controller.start(self.root, config, target, trusted_local=True)
        self.engine.reasoning = InProcessProvider(transform)
        self.service = RunService(self.root)

    def advance(self, status="NEEDS_DECISION"):
        for _ in range(60):
            result = self.engine.tick()
            if result["status"] != "RUNNING":
                self.assertEqual(result["status"], status, result)
                return self.service.decision()
        self.fail("Run failed to converge")

    def decide(self, command, answer, *, full=False):
        output = StringIO()
        with redirect_stdout(output), patch("builtins.input", side_effect=[answer]) as ask:
            self.assertEqual(decide(self.root, command, full=full), 0)
        ask.assert_called_once()
        return output.getvalue() + ask.call_args.args[0]

    def test_work_and_merge_are_distinct_decisions_and_no_model_call_is_implicit(self):
        self.start(risk="high")
        work = self.advance()
        self.assertIn("No action", self.decide("approve", "approve"))
        self.assertEqual(work, self.service.decision())
        text = self.decide("approve", "approve-work")
        for value in ("Work plan", "app.py", "Call value and require 2", "agentctl resume"):
            self.assertIn(value, text)
        self.assertEqual(self.service.decision()["recent_actions"][-1]["binding"], work["binding"])
        candidate = self.advance()
        calls = self.service.status()["model_calls"]
        text = self.decide("approve", "approve")
        for value in (candidate["base"], candidate["head"], "TASK1:test_value", "candidate_evidence",
                      "Changed files 2", "app.py", "tests/test_task_1.py", "agentctl diff", "--full"):
            self.assertIn(value, text)
        self.assertNotIn("+    return 2", text)
        self.assertNotIn("Private diff", text)
        status = self.service.status()
        self.assertEqual((status["model_calls"], status["phase"]), (calls, "merge"))
        self.assertEqual(status["product"]["base_ref_sha"], work["base"])
        recorded = self.service.decision()["recent_actions"][-1]
        self.assertEqual(recorded["decision_hash"], candidate["decision_hash"])
        self.assertEqual(recorded["binding"], candidate["binding"])
        completed = self.advance("COMPLETED")
        with redirect_stdout(StringIO()) as rendered:
            self.assertEqual(show_diff(self.root), 0)
        self.assertIn(completed["merge_sha"], rendered.getvalue())
        with self.assertRaises(Closed):
            self.decide("reject", "reject")

    def test_diff_and_findings_are_read_only_and_escape_terminal_controls(self):
        def transform(payload, result, _):
            if payload["phase"] == "developer":
                result["edits"][0]["content"] += "# \x1b[2J\u202e\x9b\r\n"
            elif payload["phase"] == "reviewer":
                result["summary"] = "One line\nFaked prompt\x1b[31m"
                result["findings"] = [dict(kind="testing", severity="low", description="Check output\u2066")]
        self.start(transform=transform)
        before = self.advance()
        # A Git driver must never hide the text of the proposed change.
        info = self.engine.repo.directory / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("*.py -diff\n")
        self.assertIn("return 2", self.service.diff(before["decision_hash"])["diff"])
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(show_diff(self.root), 0)
        text = output.getvalue()
        self.assertIn("Check output", text)
        self.assertIn("| +#", text)
        self.assertNotIn("\nFaked prompt", text)
        for bad in ("\x1b", "\u202e", "\x9b", "\r", "\u2066"):
            self.assertNotIn(bad, text)
        compact = self.decide("approve", "")
        self.assertIn("reviewer ready", compact)
        self.assertIn("low testing Check output\\u2066", compact)
        self.assertNotIn("Faked prompt", compact)
        self.assertNotIn("| +#", compact)
        self.assertIn(text, self.decide("approve", "", full=True))
        for answer in ("", "yes", "reject", EOFError(), KeyboardInterrupt()):
            with self.subTest(answer=answer):
                self.assertIn("No action", self.decide("approve", answer))
                self.assertEqual(self.service.decision(), before)
        for bad in ("", "one\x00two", UnicodeDecodeError("utf8", b"\xff", 0, 1, "invalid")):
            with self.subTest(diff=bad), patch.object(RunService, "diff", side_effect=[
                    bad if isinstance(bad, Exception) else {"diff": bad}]), patch("builtins.input") as ask:
                with redirect_stdout(StringIO()), self.assertRaises(Closed):
                    decide(self.root, "approve")
                ask.assert_not_called()
                self.assertEqual(self.service.decision(), before)
        self.decide("reject", "reject")
        self.assertEqual(self.service.status()["status"], "CANCELLED")
        self.assertEqual(self.engine.repo.resolve("main"), before["base"])

    def test_approval_rechecks_the_decision_and_run_branch_after_the_prompt(self):
        self.start()
        before = self.advance()
        def moved(_):
            self.engine.repo.text("update-ref", "refs/heads/main", before["head"])
            return "approve"
        with redirect_stdout(StringIO()), patch("builtins.input", side_effect=moved):
            with self.assertRaisesRegex(Closed, "base branch"):
                decide(self.root, "approve")
        self.engine.repo.text("update-ref", "refs/heads/main", before["base"])
        def changed(_):
            self.service.act("pause", before["decision_hash"])
            return "approve"
        with redirect_stdout(StringIO()), patch("builtins.input", side_effect=changed):
            with self.assertRaisesRegex(Closed, "changed"):
                decide(self.root, "approve")
        self.assertEqual(self.service.status()["status"], "NEEDS_DECISION")
        self.assertEqual([a["action"] for a in self.service.decision()["recent_actions"]], ["pause"])

    def test_replan_preserves_lifetime_budget_and_reject_requires_a_candidate(self):
        self.start()
        self.engine.tick()
        calls = self.service.status()["model_calls"]
        self.service.act("pause", self.service.decision()["decision_hash"])
        self.assertIn("agentctl resume", self.decide("retry", "continue"))
        self.assertFalse(self.service.status()["paused"])
        with self.assertRaises(Closed):
            self.decide("reject", "reject")
        self.decide("replan", "replan")
        self.assertEqual(self.service.status()["model_calls"], calls)
        self.assertIsNone(self.service.decision()["item"])
        self.decide("cancel", "cancel")
        self.assertEqual(self.service.status()["status"], "CANCELLED")

    def test_replan_does_not_retire_work_with_too_little_budget_left(self):
        self.start(limit=5)
        self.engine.tick()
        before = self.service.decision()
        with self.assertRaisesRegex(Closed, "Insufficient budget"):
            self.decide("replan", "replan")
        self.assertEqual(self.service.decision(), before)

    def test_retry_cannot_silently_repeat_an_unsettled_model_call(self):
        self.start()
        with patch.object(self.engine.reasoning, "execute", side_effect=Unavailable("response lost")) as call:
            self.assertEqual(self.engine.tick()["status"], "BLOCKED_POLICY")
            before = self.service.decision()
            self.assertIn("already have been charged", self.decide("retry", "retry"))
            self.assertEqual(self.service.decision(), before)
            self.decide("retry", "retry-effect")
            call.assert_called_once()
        self.assertEqual(self.service.usage()["unknown_outcomes"], 1)
        self.assertIsNone(self.service.status()["pending_effect"])
        recorded = self.service.decision()["recent_actions"][-1]
        self.assertEqual(recorded["binding"], before["pending_effect"])
        self.assertEqual(recorded["decision_hash"], before["decision_hash"])

    def test_retry_after_a_lost_review_summarizes_the_candidate_without_replaying_it(self):
        def lose_review(payload, result, _):
            if payload["phase"] == "reviewer":
                raise Unavailable("response lost")
        self.start(transform=lose_review)
        before = self.advance("BLOCKED_POLICY")
        calls = len(self.engine.reasoning.calls)
        compact = self.decide("retry", "")
        full = self.decide("retry", "", full=True)
        for text in (compact, full):
            for value in (before["pending_effect"], before["head"], "candidate_evidence",
                          "already have been charged", "retry-effect"):
                self.assertIn(value, text)
        self.assertIn("tests/test_task_1.py", compact)
        self.assertNotIn("+    return 2", compact)
        self.assertIn("+    return 2", full)
        self.assertEqual(self.service.decision(), before)
        with patch.object(RunService, "diff", side_effect=Unavailable("missing object")):
            self.assertIn("Diff unavailable", self.decide("retry", "retry-effect"))
        self.assertEqual(len(self.engine.reasoning.calls), calls)
        self.assertEqual(self.service.decision()["recent_actions"][-1]["binding"], before["pending_effect"])

    def test_receipt_recovery_never_prompts_for_a_replacement(self):
        self.start()
        with patch.object(self.engine.store, "after_receipt", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.engine.tick()
        before = self.service.decision()
        receipt = self.root / "receipts" / (before["pending_effect"] + ".json")
        delayed = receipt.rename(receipt.with_suffix(".delayed"))
        def arrive(prompt):
            self.assertIn("retry-effect", prompt)
            delayed.rename(receipt)
            return "retry-effect"
        with redirect_stdout(StringIO()), patch("builtins.input", side_effect=arrive):
            with self.assertRaisesRegex(Closed, "must be reconciled"):
                decide(self.root, "retry")
        text = self.decide("retry", "retry-effect")
        self.assertIn("reconcile-effect", text)
        self.assertEqual(self.service.decision(), before)
        self.decide("retry", "reconcile-effect")
        self.engine.tick()
        self.assertEqual(self.service.usage()["recorded_calls"], 1)
        self.assertEqual(len(self.engine.reasoning.calls), 1)

    def test_unstarted_or_exhausted_call_does_not_offer_replacement(self):
        for error in (NotDispatched("spawn"), Unavailable("timeout")):
            with self.subTest(error=error):
                self.start(limit=1)
                with patch.object(self.engine.reasoning, "execute", side_effect=error):
                    self.engine.tick()
                before = self.service.decision()
                with self.assertRaises(Closed):
                    self.decide("retry", "retry-effect")
                self.assertEqual(self.service.decision(), before)
                if not isinstance(error, NotDispatched):
                    self.assertIn("remains charged", self.decide("cancel", "cancel"))
                    self.assertEqual(self.service.status()["status"], "CANCELLED")
                    self.assertEqual(self.service.usage()["unknown_outcomes"], 1)

    def test_bound_verification_retry_does_not_replay_a_model(self):
        self.start()
        self.engine.tick()
        observe = self.engine.verification.observe
        def fail(*args, **kwargs):
            result = observe(*args, **kwargs)
            result["passed"] = False
            result["junit"]["error_identities"] = ["external.test:runner"]
            return result
        with patch.object(self.engine.verification, "observe", side_effect=fail):
            self.assertEqual(self.engine.tick()["status"], "FAILED")
        failed = self.service.decision()
        self.decide("retry", "reverify")
        recorded = self.service.decision()["recent_actions"][-1]
        self.assertEqual(recorded["action"], "reverify")
        self.assertEqual(recorded["binding"], failed["reverification_binding"])
        self.assertEqual(self.service.status()["model_calls"], 1)

    def test_nonlocal_policy_refused_without_prompt(self):
        self.start()
        store = Store(self.root)
        config = store.state["policy"]
        config["execution"].update(kind="podman", image="example/image@sha256:" + "1" * 64)
        config["publication"].update(kind="github", repository="org/repo",
                                     required_checks=[{"name": "CI", "app_id": 1}])
        store.state["policy_hash"] = authority_hash(config, store.state["goal"])
        store.save()
        with patch("builtins.input") as prompt:
            with self.assertRaisesRegex(Closed, "local Git"):
                decide(self.root, "cancel")
            prompt.assert_not_called()
