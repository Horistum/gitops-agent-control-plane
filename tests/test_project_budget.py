"""Owner token admissions, interrupted runs and crash boundaries. No live calls."""
from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import patch

from agent_runtime import project_budget
from agent_runtime.actions import action
from agent_runtime.backup import backup, restore
from agent_runtime.controller import Controller
from agent_runtime.cooldown import COOLDOWN_FILE
from agent_runtime.io import Closed, atomic_json, locked, read_json
from agent_runtime.project_budget import budget_command
from agent_runtime.service import RunService
from agent_runtime.store import Store
from agent_runtime.token_budget import TOKEN_FILE

import test_project_cli


class ProjectBudgetTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_project_cli.ProjectTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.invoke = self.fixture.invoke
        self.project = self.fixture.project

    def start(self, total=320000):
        self.fixture.isolated_test_peer()
        self.invoke(*self.fixture.setup, *(["--tokens", str(total)] if total else []))
        _, head, policy, goal, _ = self.project.inputs("Return two")
        return self.project.start(policy, goal, head)

    def test_preview_decline_and_rejected_totals_never_mutate_or_dispatch(self):
        root = self.start().root
        files = [self.project.settings, root / "state.json", root / TOKEN_FILE]
        before = [f.read_bytes() for f in files]
        with patch("subprocess.Popen", side_effect=AssertionError("unexpected external process")):
            with patch("agent_runtime.project_budget.locked", side_effect=AssertionError("writer lock")):
                self.assertIn("0 / 320000", self.invoke("budget"))
            for answer in ("", "increase", "increase 450000"):
                self.assertIn("unchanged", self.invoke("budget", "--tokens", "500000", answer=answer))
            for total in (1, 320000, 10**12 + 1):
                self.invoke("budget", "--tokens", str(total), expected=2)
            with self.assertRaises(Closed), redirect_stdout(StringIO()):
                budget_command(root, True)
        self.assertEqual([f.read_bytes() for f in files], before)

    def test_unknown_keeps_exact_pending_effect_charge_cooldown_and_separate_retry(self):
        root = self.fixture.blocked_codex()
        before = Store(root).state
        service = RunService(root)
        usage = service.usage()
        self.assertEqual(usage["unknown_outcomes"], 1)
        files = [self.project.settings, root / COOLDOWN_FILE, root / TOKEN_FILE]
        original = [f.read_bytes() for f in files]
        with patch("agent_runtime.reasoning.run") as provider:
            preview = self.invoke("budget")
            self.assertIn("Estimated replacement", preview)
            self.assertIn("later role minimums", preview)
            self.invoke("budget", "--tokens", "450000", answer="increase 450000")
            self.assertIn("450000", self.invoke("usage"))
            self.assertEqual(Controller.resume(root).tick()["status"], "BLOCKED_POLICY")
            provider.assert_not_called()
        after = Store(root).state
        for key in ("policy_hash", "policy", "runtime_hash", "pending", "effect_epoch", "diagnostic",
                    "status", "reason", "model_calls", "discovery", "task"):
            self.assertEqual(before[key], after[key], key)
        self.assertEqual([f.read_bytes() for f in files], original)
        updated = service.usage()
        for key in ("charged", "unknown", "estimated_tokens"):
            self.assertEqual(updated["token_budget"][key], usage["token_budget"][key])
        self.assertEqual(updated["token_budget"]["limit"], 450000)
        self.assertEqual(updated["owner_actions"], {"increase-budget": 1})
        self.assertIn("retry-effect", service.decision()["actions"])

    def test_increase_does_not_replace_an_unknown_or_refund_an_abandoned_call(self):
        engine = self.start()
        root = engine.root
        service = RunService(root)
        for attempt in (1, 2):
            with patch.object(engine.reasoning, "execute", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    engine.tick()
            self.assertEqual(engine.tick()["diagnostic"]["code"], "MODEL_OUTCOME_UNKNOWN")
            decision = service.decision()
            if attempt == 1:
                service.act("retry-effect", decision["decision_hash"], binding=decision["pending_effect"])
        before = service.usage()
        self.assertEqual(before["unknown_outcomes"], 2)
        self.assertEqual(sorted(row["abandoned"] for row in before["uncertain_calls"]), [False, True])
        with patch("subprocess.Popen", side_effect=AssertionError("unexpected external process")):
            self.invoke("budget", "--tokens", "480000", answer="increase 480000")
        after = service.usage()
        self.assertEqual(after["uncertain_calls"], before["uncertain_calls"])
        self.assertEqual(after["token_budget"]["charged"], before["token_budget"]["charged"])
        self.assertEqual(after["reserved_calls"], 2)
        with self.assertRaisesRegex(Closed, "changed"):
            service.act("retry-effect", decision["decision_hash"], binding=decision["pending_effect"])
        self.assertEqual(service.decision()["pending_effect"], decision["pending_effect"])

    def test_discovery_admission_recovery_requires_enough_tokens_and_explicit_resume(self):
        engine = self.start(12001)
        with patch("agent_runtime.reasoning.run") as provider:
            hold = engine.tick()
            self.assertEqual(hold["diagnostic"]["code"], "TOKEN_BUDGET_EXHAUSTED")
            amount = hold["diagnostic"]["details"]["estimated"]
            self.assertIn(str(amount), self.invoke("budget"))
            self.invoke("budget", "--tokens", str(amount - 1), expected=2)
            self.assertEqual(Store(engine.root).state["revision"], hold["revision"])
            self.invoke("budget", "--tokens", "500000", answer="increase 500000")
            after = Store(engine.root).state
            self.assertEqual((after["status"], after["phase"], after["model_calls"]), ("RUNNING", "reconcile", 0))
            self.assertEqual(after["discovery"], engine.state["discovery"])
            provider.assert_not_called()
        # The controller instance predates the grant. Its first tick must reload the cap.
        self.assertEqual(engine.tick()["phase"], "baseline")
        self.assertEqual(engine.store.token_budget.report()["limit"], 500000)

    def test_active_task_release_preserves_attempt_receipts_and_prior_charges(self):
        # A first pass fits at admission. A larger than expected response
        # leaves enough for the architect alone, but no longer the full route.
        engine = self.start(120000)
        execute = engine.reasoning.execute

        def discovery(payload):
            return dict(execute(payload), usage=dict(input_tokens=12000, output_tokens=35000))

        with patch.object(engine.reasoning, "execute", side_effect=discovery):
            self.assertEqual(engine.tick()["phase"], "baseline")
        self.assertEqual(engine.tick()["phase"], "architect")
        hold = engine.tick()
        self.assertEqual(hold["diagnostic"]["code"], "TOKEN_BUDGET_EXHAUSTED")
        details = hold["diagnostic"]["details"]
        self.assertGreater(details["estimated"], details["remaining"])
        self.assertLess(details["estimated"] - details["delivery_reserve"], details["remaining"])
        status = self.invoke("status")
        self.assertIn("agentctl budget", status)
        self.assertIn("agentctl cancel", status)
        self.assertNotIn("agentctl replan", status)
        before = engine.state
        charge = engine.store.token_budget.report()["charged"]
        self.assertGreater(charge, 0)
        with patch("agent_runtime.reasoning.run") as provider:
            self.invoke("budget", "--tokens", "425000", answer="increase 425000")
            resumed = Controller.resume(engine.root)
            provider.assert_not_called()
        self.assertEqual((resumed.state["status"], resumed.task["phase"]), ("RUNNING", "architect"))
        for key in ("policy", "goal", "receipts", "effect_epoch", "model_calls", "archive"):
            self.assertEqual(resumed.state[key], before[key])
        for key in ("base", "head", "attempt", "turn", "repairs", "baseline"):
            self.assertEqual(resumed.task[key], before["task"][key])
        self.assertEqual(resumed.store.token_budget.report()["charged"], charge)
        self.assertEqual(resumed.tick()["model_calls"], before["model_calls"] + 1)

    def test_confirmation_drops_lock_then_refuses_a_stale_revision(self):
        root = self.start().root

        def concurrent_pause(_):
            action(root, "pause")
            return "increase 500000"

        with patch("builtins.input", side_effect=concurrent_pause), redirect_stdout(StringIO()):
            with self.assertRaisesRegex(Closed, "changed"):
                budget_command(root, 500000)
        self.assertTrue(Store(root).state["paused"])
        self.assertEqual(RunService(root).usage()["token_budget"]["limit"], 320000)
        with locked(root):
            self.assertIn("0 / 320000", self.invoke("budget"))
            self.assertIn("Another writer", self.invoke("budget", "--tokens", "500000", expected=2))

    def test_watch_during_model_dispatch_receipt_settlement_and_baseline(self):
        engine = self.start()
        root = engine.root
        execute = engine.reasoning.execute
        observations = []

        def watch():
            state = Store(root).state
            budget = RunService(root).usage()["token_budget"]
            files = [root / "state.json", root / TOKEN_FILE]
            before = [f.read_bytes() for f in files]
            with patch("subprocess.Popen", side_effect=AssertionError("unexpected external process")):
                text = self.invoke("budget")
            self.assertIn(f"Token admission {budget['charged']} / 320000", text)
            self.assertIn("Pending effect", text)
            self.assertNotIn("Estimated replacement", text)
            self.assertNotIn("Planning total", text)
            self.assertNotIn("increase", text.lower())
            self.assertEqual([f.read_bytes() for f in files], before)
            observations.append((state["pending"]["kind"], budget["unknown"]))

        def discovery(payload):
            watch()
            return dict(execute(payload), usage={"input_tokens": 130, "output_tokens": 20})

        engine.store.after_receipt = lambda _: watch()
        with patch.object(engine.reasoning, "execute", side_effect=discovery):
            self.assertEqual(engine.tick()["phase"], "baseline")
        self.assertEqual(engine.tick()["phase"], "architect")
        self.assertEqual(observations, [("model", 1), ("model", 0), ("verify", 0)])
        self.assertIn("Planning total", self.invoke("budget"))
        self.assertIn("Token admission 150 / 320000", self.invoke("budget"))

    def test_observation_reloads_only_if_a_writer_advanced_the_snapshot(self):
        engine = self.start()
        check = project_budget._checked_budget
        attempts = []

        def concurrent_tick(store, **kwargs):
            attempts.append(store.state["revision"])
            if len(attempts) == 1:
                engine.tick()
            return check(store, **kwargs)

        with patch.object(project_budget, "_checked_budget", side_effect=concurrent_tick):
            text = self.invoke("budget")
        self.assertEqual(len(attempts), 2)
        self.assertGreater(attempts[1], attempts[0])
        self.assertIn("Model calls 1 /", text)
        self.assertEqual(text.count("Token admission"), 1)

        (engine.root / TOKEN_FILE).unlink()
        with locked(engine.root):
            self.assertIn("missing", self.invoke("budget", expected=2))
        self.assertFalse((engine.root / TOKEN_FILE).exists())

    def test_atomic_failure_then_chained_increases_survive_backup_and_detect_corruption(self):
        root = self.start().root
        original = (root / "state.json").read_bytes()
        ledger = (root / TOKEN_FILE).read_bytes()
        with patch("agent_runtime.store.atomic_json", side_effect=OSError("disk full")):
            self.assertIn("disk full", self.invoke("budget", "--tokens", "450000",
                                                  answer="increase 450000", expected=2))
        self.assertEqual((root / "state.json").read_bytes(), original)
        for total in (450000, 550000):
            self.invoke("budget", "--tokens", str(total), answer=f"increase {total}")
        self.assertEqual((root / TOKEN_FILE).read_bytes(), ledger)
        action(root, "pause")
        output = self.fixture.root / "backup.zip"
        target = self.fixture.root / "restored"
        backup(root, output)
        restore(output, target)
        self.assertEqual(Controller.resume(target).store.token_budget.report()["limit"], 550000)
        state = read_json(root / "state.json")
        state["human_actions"][0]["token_budget"]["total"] = 999999
        atomic_json(root / "state.json", state)
        with self.assertRaisesRegex(Closed, "Invalid owner"):
            Controller.resume(root)

    def test_runtime_drift_and_missing_ledger_fail_closed(self):
        root = self.start().root
        before = (root / "state.json").read_bytes()
        with patch("agent_runtime.project_budget.runtime_fingerprint", return_value="0" * 64):
            self.assertIn("Runtime changed", self.invoke("budget", expected=2))
            self.assertIn("Runtime changed", self.invoke("budget", "--tokens", "500000",
                                                        answer="increase 500000", expected=2))
        (root / TOKEN_FILE).unlink()
        self.assertIn("missing", self.invoke("budget", "--tokens", "500000", answer="increase 500000", expected=2))
        self.assertEqual((root / "state.json").read_bytes(), before)
        self.assertFalse((root / TOKEN_FILE).exists())

    def test_terminal_run_cannot_be_reopened(self):
        root = self.start().root
        action(root, "cancel")
        self.assertIn("active run", self.invoke("budget", "--tokens", "500000", answer="increase 500000", expected=2))
        self.assertEqual(Store(root).state["status"], "CANCELLED")

    def test_role_hold_cannot_be_released_by_a_total_increase(self):
        self.fixture.isolated_test_peer()
        self.invoke(*self.fixture.setup, "--tokens", "320000")
        _, head, policy, goal, _ = self.project.inputs("Return two")
        policy["limits"]["tokens"]["limits"]["discovery"] = 1
        engine = self.project.start(policy, goal, head)
        hold = engine.tick()
        self.assertEqual(hold["diagnostic"]["details"]["scope"], "role")
        self.assertIn("role limit", self.invoke("budget", "--tokens", "500000",
                                                answer="increase 500000", expected=2))
        self.assertEqual(Store(engine.root).state["revision"], hold["revision"])

    def test_does_not_create_new_token_policy(self):
        root = self.start(None).root
        self.assertIn("no local token", self.invoke("budget", "--tokens", "500000",
                                                   answer="increase 500000", expected=2))
        self.assertFalse((root / TOKEN_FILE).exists())
