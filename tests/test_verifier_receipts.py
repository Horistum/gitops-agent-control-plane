"""Rejected observations are durable, explicit and never evidence of success."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.actions import action
from agent_runtime.controller import Controller
from agent_runtime.decisions import decision_document
from agent_runtime.doctor import diagnose
from agent_runtime.io import Closed
from agent_runtime.verification import Verification, validate_selectors
from runtime_support import build_product, goal, policy, InProcessProvider


class Crash(BaseException):
    pass


CASE = '<testcase classname="Group" name="check"/>'
DUPLICATE = f"<testsuite>{CASE}{CASE}</testsuite>"


class VerifierReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        build_product(self.root / "product")
        self.config = policy(self.root / "product")

    def start(self, command):
        self.config["execution"]["commands"] = [["python3", "-c", command]]
        engine = Controller.start(self.root / "run", self.config, goal(), trusted_local=True)
        engine.reasoning = InProcessProvider()
        self.assertEqual(engine.tick()["phase"], "baseline")
        return engine

    def xml(self, text):
        return self.start(f"from pathlib import Path; Path('results').mkdir(); Path('results/out.xml').write_text({text!r})")

    def rejected(self, engine, code):
        result = engine.tick()
        self.assertEqual(result["status"], "FAILED", result)
        self.assertEqual(result["diagnostic"]["code"], code)
        self.assertIsNone(engine.state["pending"])
        decision = decision_document(engine.state)
        self.assertTrue({"cancel", "replan", "reverify"} <= set(decision["actions"]), decision["actions"])
        self.assertFalse(decision["approvable"])
        return decision

    def test_duplicate_identity_recovery_after_crash_consumes_receipt_once(self):
        engine = self.xml(DUPLICATE)
        engine.store.after_receipt = lambda _: (_ for _ in ()).throw(Crash())
        with self.assertRaises(Crash):
            engine.tick()
        resumed = Controller(engine.root)
        with patch.object(resumed.verification, "observe", side_effect=AssertionError) as observe:
            decision = self.rejected(resumed, "JUNIT_ID_DUPLICATE")
            observe.assert_not_called()
        action(engine.root, "reverify", decision["reverification_binding"])
        again = Controller(engine.root)
        self.rejected(again, "JUNIT_ID_DUPLICATE")
        self.assertEqual(again.state["model_calls"], 1)
        self.assertEqual(again.task["reverifications"], 1)
        action(engine.root, "cancel")
        self.assertEqual(Controller(engine.root).state["status"], "CANCELLED")

    def test_restart_between_negative_control_and_verification_does_not_repeat_either(self):
        engine = Controller.start(self.root / "run", self.config, goal(), trusted_local=True)
        engine.reasoning = InProcessProvider()
        for _ in range(25):
            if engine.task and engine.task["phase"] == "independent_baseline":
                break
            self.assertEqual(engine.tick()["status"], "RUNNING")

        def crash_on_verify(_):
            if engine.state["pending"]["kind"] == "verify":
                raise Crash()

        engine.store.after_receipt = crash_on_verify
        with self.assertRaises(Crash):
            engine.tick()
        resumed = Controller(engine.root)
        self.assertEqual(resumed.state["pending"]["request"]["payload"]["phase"], "independent_baseline")
        with patch.object(resumed.repo, "commit", side_effect=AssertionError), patch.object(
                resumed.verification, "observe", side_effect=AssertionError):
            result = resumed.tick()
        self.assertEqual(result["phase"], "independent_verify", result)
        self.assertIsNone(resumed.state["pending"])

    def test_missing_identity(self):
        self.rejected(self.xml('<testcase classname=" " name="bad"/>'), "JUNIT_ID_MISSING")

    def test_unrecognized_report_encoding(self):
        self.rejected(self.xml('<?xml version="1.0" encoding="unknown-encoding"?><testsuite/>'), "JUNIT_INVALID")

    def test_terminated_oversized_process_has_no_pending_effect(self):
        self.rejected(self.start("print('x'*2000001)"), "PROCESS_OUTPUT_LIMIT")

    def test_unconfirmed_cleanup_does_not_clear_intent(self):
        engine = self.xml(CASE)
        with patch.object(engine.verification, "observe", side_effect=OSError("interrupted")):
            engine.tick()
        self.assertEqual(engine.state["pending"]["kind"], "verify")
        self.assertNotIn("reverify", decision_document(engine.state)["actions"])
        verifier = Verification({**self.config["execution"], "kind": "podman"})
        with patch("agent_runtime.verification.run", side_effect=[
                Closed("too large", code="PROCESS_OUTPUT_LIMIT"), Closed("cleanup failed", code="PROCESS_FAILED")]):
            with self.assertRaisesRegex(Closed, "cleanup failed"):
                verifier.command(["python3"], self.root)

    def test_sample_reports_are_checked_without_running_them(self):
        folder = self.root / "results"
        folder.mkdir()
        (folder / "test.xml").write_text(CASE)
        result = diagnose(self.config, goal(), junit_root=self.root)
        self.assertEqual(result["junit_sample"], {"executed": 1, "skipped": 0, "sample_only": True})
        self.assertEqual(result["path_policy"]["status"], "compared")
        (folder / "copy.xml").write_text(CASE)
        result = diagnose(self.config, goal(), junit_root=self.root)
        self.assertEqual(result["checks"]["junit_sample"], "failed")
        self.assertEqual(result["junit_sample"]["diagnostic"]["code"], "JUNIT_ID_DUPLICATE")

    def test_unsafe_selectors_are_refused_before_execution(self):
        for selector in ("../outside", "/absolute", "nested**/*.xml", "reports/", "**", "."):
            with self.subTest(selector=selector), self.assertRaises(Closed):
                validate_selectors([selector])
