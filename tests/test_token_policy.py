"""Opt-in controller token policy. All provider responses are local test data."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from agent_runtime.actions import action
from agent_runtime.backup import backup, restore
from agent_runtime.contracts import validate_configuration
from agent_runtime.controller import Controller
from agent_runtime.io import Closed, NotDispatched, Unavailable
from agent_runtime.service import RunService
from agent_runtime.store import Store
from agent_runtime.token_budget import TOKEN_FILE, TokenBudget
from agent_runtime.usage import usage_report
from runtime_support import InProcessProvider, build_product, goal, policy


class TokenPolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run = self.root / "run"
        self.product = self.root / "product"
        build_product(self.product)
        self.policy = policy(self.product)
        self.settings = dict(total=150_000, limits={"discovery": 30_000}, overhead=9000, output_reserve=2000)

    def start(self, **settings):
        self.policy["limits"]["tokens"] = {**self.settings, **settings}
        return Controller.start(self.run, self.policy, goal(), trusted_local=True)

    def test_strict_optional_settings(self):
        validate_configuration(self.policy, goal())
        for invalid in (None, {}, {"limits": {}}, {**self.settings, "extra": False},
                        {**self.settings, "total": -1}, {**self.settings, "total": 1.0},
                        {**self.settings, "output_reserve": 0}, {**self.settings, "overhead": True},
                        {**self.settings, "limits": {"typo": 123}},
                        {**self.settings, "limits": {"tester": 1.0}},
                        {**self.settings, "limits": {"reviewer": 10**12 + 1}}):
            self.policy["limits"]["tokens"] = invalid
            with self.subTest(settings=invalid), self.assertRaises((Closed, ValueError)):
                validate_configuration(self.policy, goal())
        with self.assertRaises(Closed):
            self.policy["limits"]["tokens"] = self.settings
            Controller.start(self.run, self.policy, goal(), trusted_local=True, external_budget=True)
        self.assertFalse(self.run.exists())

    def test_legacy_run_has_no_ledger_or_additional_usage_fields(self):
        engine = Controller.start(self.run, self.policy, goal(), trusted_local=True)
        self.assertNotIn("external_budget", engine.state)
        self.assertIsNone(Controller.resume(self.run).store.token_budget)
        self.assertNotIn("token_budget", RunService(self.run).usage())
        self.assertFalse((self.run / TOKEN_FILE).exists())

    def test_budget_before_credentials_and_first_model_reservation(self):
        engine = self.start(limits={"discovery": 0})
        engine.reasoning = Mock()
        status = engine.tick()
        self.assertEqual(status["status"], "BLOCKED_POLICY")
        self.assertEqual(status["model_calls"], 0)
        self.assertEqual(status["diagnostic"]["code"], "TOKEN_BUDGET_EXHAUSTED")
        engine.reasoning.prepare.assert_not_called()
        engine.reasoning.execute.assert_not_called()
        self.assertEqual(RunService(self.run).usage()["token_budget"]["reserved"], 0)

    def test_resume_and_backup_preserve_actual_charges_and_role_limit(self):
        engine = self.start(limits={"architect": 0})
        engine.reasoning = InProcessProvider()
        execute = engine.reasoning.execute

        def metered(payload):
            return {**execute(payload), "usage": {"input_tokens": 40, "cached_input_tokens": 7,
                                                "output_tokens": 10}}

        engine.reasoning.execute = metered
        older = Store(self.run)
        self.assertEqual(engine.tick()["status"], "RUNNING")
        self.assertEqual(usage_report(older)["token_budget"]["charged"], 0)
        saved = RunService(self.run).usage()["token_budget"]
        self.assertEqual(saved["by_role"]["discovery"]["charged"], 50)
        self.assertEqual(Controller.resume(self.run).store.token_budget.report(), saved)
        action(self.run, "pause")
        archive, restored = self.root / "run.zip", self.root / "restored"
        backup(self.run, archive)
        with ZipFile(archive) as contents:
            self.assertIn(TOKEN_FILE, contents.namelist())
        restore(archive, restored)
        self.assertEqual(RunService(restored).usage()["token_budget"], saved)
        action(restored, "continue")
        engine = Controller.resume(restored)
        engine.reasoning = Mock()
        for _ in range(3):
            status = engine.tick()
            if status["status"] != "RUNNING":
                break
        self.assertEqual(status["diagnostic"]["code"], "TOKEN_BUDGET_EXHAUSTED")
        self.assertEqual(status["model_calls"], 1)
        engine.reasoning.execute.assert_not_called()

    def test_lost_or_rolled_back_ledger_cannot_replenish_tokens(self):
        engine = self.start()
        path = self.run / TOKEN_FILE
        empty = path.read_bytes()
        engine.reasoning = InProcessProvider()
        engine.tick()
        path.write_bytes(empty)
        with self.assertRaisesRegex(Closed, "reservations"):
            engine.tick()
        action(self.run, "pause")
        with self.assertRaisesRegex(Closed, "ledger"):
            backup(self.run, self.root / "archive.zip")
        path.unlink()
        with self.assertRaisesRegex(Closed, "missing"):
            Controller.resume(self.run)
        self.assertFalse(path.exists())

    def test_interrupted_initialization_and_receipt_recovery(self):
        with patch.object(Store, "save", side_effect=OSError), self.assertRaises(OSError):
            self.start()
        engine = Controller.resume(self.run)
        engine.reasoning = InProcessProvider()

        class Crash(BaseException):
            pass

        engine.store.after_receipt = Mock(side_effect=Crash)
        with self.assertRaises(Crash):
            engine.tick()
        before = (self.run / TOKEN_FILE).read_bytes()
        projected = RunService(self.run).usage()["token_budget"]
        self.assertEqual((self.run / TOKEN_FILE).read_bytes(), before)
        self.assertEqual(projected["recorded"], 1)
        self.assertGreater(projected["estimated_tokens"], 0)
        engine = Controller.resume(self.run)
        engine.reasoning = Mock()
        self.assertEqual(engine.tick()["status"], "RUNNING")
        engine.reasoning.execute.assert_not_called()
        self.assertEqual(engine.store.token_budget.report(), projected)

    def test_proven_non_dispatch_and_uncertain_call_retain_distinct_costs(self):
        engine = self.start()
        engine.clock = lambda: 1000
        with patch("agent_runtime.reasoning.run", side_effect=NotDispatched("spawn")):
            engine.tick()
        report = RunService(self.run).usage()["token_budget"]
        self.assertEqual((report["charged"], report["not_dispatched"]), (0, 1))
        engine = Controller.resume(self.run)
        with patch("agent_runtime.reasoning.run", side_effect=Unavailable("timeout")):
            engine.tick()
        report = RunService(self.run).usage()["token_budget"]
        self.assertEqual((report["reserved"], report["unknown"]), (1, 1))
        self.assertGreater(report["charged"], 0)

    def test_external_budget_is_bound_through_bootstrap_and_normal_resume(self):
        with patch.object(Store, "save", side_effect=OSError), self.assertRaises(OSError):
            Controller.start(self.run, self.policy, goal(), trusted_local=True, external_budget=True)
        engine = Controller.resume(self.run)
        self.assertTrue(engine.state["external_budget"])
        revision = engine.state["revision"]
        with self.assertRaises(Closed) as denied:
            engine.tick()
        self.assertEqual(denied.exception.code, "TOKEN_BUDGET_REQUIRED")
        self.assertEqual(Store(self.run).state["revision"], revision)
        perform = Mock()
        with self.assertRaisesRegex(Closed, "owning controller"):
            engine.store.effect("model", {"phase": "discovery"}, perform)
        perform.assert_not_called()
        engine.store.token_budget = TokenBudget(self.root / "shared.json", **self.settings)
        engine.reasoning = InProcessProvider()
        self.assertEqual(engine.tick()["model_calls"], 1)
        self.assertEqual(engine.store.token_budget.report()["recorded"], 1)
        self.assertNotIn("token_budget", RunService(self.run).usage())
        with self.assertRaisesRegex(Closed, "owning controller"):
            Controller(self.run).tick()
        engine.state.pop("external_budget")
        engine.store.save()
        with self.assertRaisesRegex(Closed, "authority"):
            Controller(self.run)
