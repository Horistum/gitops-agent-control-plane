"""Approval and restart must depend on retained evidence, even after a crash."""
from contextlib import contextmanager
from dataclasses import replace
import unittest
from unittest.mock import patch

from agent_runtime.actions import action
from agent_runtime.controller import Controller
from agent_runtime.io import Closed
from agent_runtime.lifecycle import require_candidate
import test_production_checks as fixtures


class CandidateReceipts(unittest.TestCase):
    def setUp(self):
        case = fixtures.EarlyChecks()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.assertEqual(case.drive(replace(case.grant, allow_private_merge=False)), "hold")
        self.trial = case.trial
        self.root = case.service.root
        self.state = self.trial.state()
        self.assertEqual(self.state["status"], "NEEDS_DECISION")
        self.bindings = self.state["task"]["proof_receipts"]

    @contextmanager
    def missing(self, phase):
        path = self.root / "receipts" / (self.bindings[phase] + ".json")
        backup = path.with_suffix(".offline")
        path.rename(backup)
        try:
            yield
        finally:
            backup.rename(path)

    def complete(self):
        self.trial.invoke("resume")
        after = self.trial.state()
        self.assertEqual(after["status"], "COMPLETED")
        self.assertEqual(after["model_calls"], self.state["model_calls"])

    def test_owner_requires_each_original_observation(self):
        for phase in ("baseline", "verify", "independent_baseline", "independent_verify",
                      "reviewer", "architect_accept"):
            with self.subTest(phase=phase), self.missing(phase):
                self.trial.invoke("approve", answer="approve", expected=2)
                self.assertEqual(self.trial.state(), self.state)
        self.trial.invoke("approve", answer="approve")
        self.complete()

    def test_approval_requires_all_due_integration_evidence(self):
        with patch("agent_runtime.lifecycle.needs_integration", return_value=True):
            self.trial.invoke("approve", answer="approve", expected=2)
        self.assertEqual(self.trial.state(), self.state)

    def test_swapped_receipt_consumption_and_summary_cannot_substitute_for_review(self):
        engine = Controller(self.root)
        task = engine.task
        require_candidate(engine)
        for mapping, replacement in (
                (task["proof_receipts"], dict(reviewer=self.bindings["architect_accept"])),
                (engine.state["receipts"][self.bindings["reviewer"]], dict(output_hash="f" * 64)),
                (task["role_results"]["reviewer"], dict(summary="Different disposition"))):
            with patch.dict(mapping, replacement), self.assertRaises(Closed):
                require_candidate(engine)
        require_candidate(engine)

    def interrupt_merge(self, *, written):
        self.trial.invoke("approve", answer="approve")
        engine = Controller(self.root)
        merge = engine.repo.merge_local

        def interrupt(*args, **kwargs):
            if written:
                merge(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(engine.repo, "merge_local", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            engine.tick()
        pending = self.trial.state()["pending"]
        self.assertEqual(pending["kind"], "merge")
        return pending

    def test_crash_before_write_cannot_bypass_revalidation(self):
        pending = self.interrupt_merge(written=False)
        with self.missing("reviewer"):
            engine = Controller(self.root)
            engine.tick()
            self.assertTrue(engine.state["paused"])
            self.assertEqual(engine.task["phase"], "merge")
            self.assertEqual(engine.state["pending"], pending)
            self.assertEqual(engine.repo.resolve(engine.repo.branch), self.state["task"]["base"])
        action(self.root, "continue")
        self.complete()

    def test_crash_after_write_reconciles_the_exact_owned_merge(self):
        self.interrupt_merge(written=True)
        with self.missing("reviewer"):
            engine = Controller(self.root)
            committed = engine.repo.resolve(engine.repo.branch)
            self.assertNotEqual(committed, self.state["task"]["base"])
            engine.tick()
            self.assertEqual(engine.task["phase"], "postmerge")
            self.assertEqual(engine.task["merge_sha"], committed)
            self.assertIsNone(engine.state["pending"])
        self.complete()
