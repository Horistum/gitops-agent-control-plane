"""Model interruption boundaries on a real local run, without any live provider."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from agent_runtime.actions import action
from agent_runtime.backup import backup, restore
from agent_runtime.controller import Controller
from agent_runtime.cooldown import COOLDOWN_FILE
from agent_runtime.io import Closed, NotDispatched
from agent_runtime.recovery import can_cancel_pending_model
from agent_runtime.service import RunService
from agent_runtime.store import Store
from runtime_support import InProcessProvider, build_product, goal, policy


class InterruptedRunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run = self.root / "run"
        self.service = RunService(self.run)
        product = self.root / "product"
        build_product(product)
        self.policy = policy(product)
        self.policy["limits"]["tokens"] = dict(total=300000, limits={}, overhead=1000, output_reserve=2000)

    def start(self):
        return Controller.start(self.run, self.policy, goal(approval=True), trusted_local=True)

    def interrupt(self, engine):
        with patch.object(engine.reasoning, "execute", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.tick()
        with patch("agent_runtime.reasoning.run") as dispatch:
            held = Controller.resume(self.run).tick()
            dispatch.assert_not_called()
        self.assertEqual(held["diagnostic"]["code"], "MODEL_OUTCOME_UNKNOWN")
        return self.service.decision()

    def test_interrupted_final_call_can_stop_without_reset_or_replacement(self):
        self.policy["limits"]["model_calls"] = 1
        decision = self.interrupt(self.start())
        self.assertIn("cancel", decision["actions"])
        self.assertNotIn("retry-effect", decision["actions"])
        charge = self.service.usage()["token_budget"]["charged"]
        self.assertGreater(charge, 0)
        with self.assertRaisesRegex(Closed, "decision hash"):
            action(self.run, "cancel")
        with self.assertRaises(Closed):
            self.service.act("cancel", decision["decision_hash"], binding="f" * 64)
        action(self.run, "pause")
        with self.assertRaisesRegex(Closed, "changed"):
            self.service.act("cancel", decision["decision_hash"])
        action(self.run, "continue")
        with patch("agent_runtime.reasoning.run") as dispatch:
            self.service.act("cancel", self.service.decision()["decision_hash"])
            stopped = Controller.resume(self.run).tick()
            dispatch.assert_not_called()
        self.assertEqual(stopped["status"], "CANCELLED")
        self.assertIsNone(stopped["pending_effect"])
        report = self.service.usage()
        self.assertEqual(report["unknown_outcomes"], 1)
        self.assertEqual(report["token_budget"]["charged"], charge)
        self.assertEqual(report["uncertain_calls"], [dict(effect_id=decision["pending_effect"],
            abandoned=True, status="unknown_outcome")])
        self.assertEqual(self.service.decision()["recent_actions"][-1]["binding"], decision["pending_effect"])

    def test_terminal_stop_does_not_cover_external_or_unresolved_repository_effects(self):
        self.interrupt(self.start())
        state = Store(self.run).state
        self.assertTrue(can_cancel_pending_model(state))
        for change in (
            {"status": "RUNNING"},
            {"pending": dict(state["pending"], kind="merge")},
            {"pending": dict(state["pending"], dispatch_state="invalid")},
            {"task": {"merge_sha": "a" * 40}},
            {"task": {"pr": {"number": 2}}},
            {"policy": dict(self.policy, publication={"kind": "github"})},
            {"policy": dict(self.policy, reasoning={"worker": {}})},
            {"external_budget": True},
        ):
            self.assertFalse(can_cancel_pending_model({**state, **change}))

    def test_interrupted_unstarted_call_can_stop_on_either_side_of_reservation(self):
        for admitted in (False, True):
            root = self.root / str(admitted)
            engine = Controller.start(root, self.policy, goal(), trusted_local=True)
            service = RunService(root)
            reserve = engine.store.token_budget.reserve

            def stop(*args):
                if admitted:
                    reserve(*args)
                raise KeyboardInterrupt

            with self.subTest(admitted=admitted), patch.object(engine.store.token_budget, "reserve", stop), \
                    patch("agent_runtime.reasoning.run") as dispatch:
                with self.assertRaises(KeyboardInterrupt):
                    engine.tick()
                decision = service.decision()
                self.assertIn("cancel", decision["actions"])
                self.assertNotIn("retry-effect", decision["actions"])
                with self.assertRaisesRegex(Closed, "decision hash"):
                    action(root, "cancel")
                service.act("cancel", decision["decision_hash"])
                restarted = Controller.resume(root)
                self.assertEqual(restarted.tick()["status"], "CANCELLED")
                dispatch.assert_not_called()
                usage = service.usage()
                self.assertEqual((usage["reserved_calls"], usage["not_dispatched"], usage["unknown_outcomes"]),
                                 (1, 1, 0))
                self.assertEqual(usage["token_budget"]["not_dispatched"], 1)
                self.assertEqual(usage["token_budget"]["estimated_tokens"], 0)
                self.assertEqual(restarted.store.token_budget.report()["charged"], 0)
                restarted.store.token_budget.check_run(restarted.state)

    def test_technical_continue_preserves_same_active_model_intent(self):
        engine = self.start()
        engine.reasoning = InProcessProvider()
        engine.tick()
        self.assertEqual(engine.tick()["phase"], "architect")
        now = 100
        engine.clock = lambda: now
        with patch.object(engine.reasoning, "execute", side_effect=NotDispatched("spawn")):
            for _ in range(7):
                status = engine.tick()
                now = engine.state["technical_recovery"]["next_attempt"]
        self.assertEqual(status["diagnostic"]["code"], "TECHNICAL_RETRY_EXHAUSTED")
        decision = self.service.decision()
        self.assertTrue(decision["technical_continue_allowed"])
        self.service.act("continue", decision["decision_hash"])
        provider = InProcessProvider()
        resumed = Controller(self.run, reasoning=provider)
        self.assertEqual(resumed.tick()["status"], "RUNNING")
        self.assertEqual(provider.calls[0]["effect_id"], decision["pending_effect"])
        self.assertIsNone(resumed.state["pending"])
        self.assertEqual(self.service.usage()["reserved_calls"], 2)

    def test_restored_receipt_blocks_cancellation_even_after_review(self):
        engine = self.start()
        engine.reasoning = InProcessProvider()
        with patch.object(engine.store, "after_receipt", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.tick()
        pending = Store(self.run).state["pending"]
        path = self.run / "receipts" / (pending["id"] + ".json")
        saved = path.read_bytes()
        path.unlink()
        Controller.resume(self.run).tick()
        decision = self.service.decision()
        path.write_bytes(saved)
        with self.assertRaisesRegex(Closed, "reconciled"):
            self.service.act("cancel", decision["decision_hash"])
        cancel = next(row for row in self.service.explain()["actions"] if row["id"] == "cancel")
        self.assertFalse(cancel["enabled"])
        self.service.act("reconcile-effect", decision["decision_hash"], binding=pending["id"])
        with patch("agent_runtime.reasoning.run") as dispatch:
            self.assertEqual(Controller.resume(self.run).tick()["phase"], "baseline")
            dispatch.assert_not_called()
        self.assertEqual(self.service.usage()["reserved_calls"], 1)

    def test_active_retry_restores_original_role_frame_and_counts_both_calls(self):
        engine = self.start()
        engine.reasoning = InProcessProvider()
        engine.tick()
        self.assertEqual(engine.tick()["phase"], "architect")
        decision = self.interrupt(engine)
        previous = Store(self.run).state["pending"]["request"]["payload"]
        self.service.act("retry-effect", decision["decision_hash"], binding=decision["pending_effect"])
        replacement = InProcessProvider()
        Controller(self.run, reasoning=replacement).tick()
        self.assertEqual(len(replacement.calls), 1)
        sent = replacement.calls[0]
        self.assertNotEqual(sent.pop("effect_id"), decision["pending_effect"])
        self.assertEqual(sent, previous)
        usage = self.service.usage()
        self.assertEqual((usage["recorded_calls"], usage["unknown_outcomes"], usage["reserved_calls"]), (2, 1, 3))

    def test_codex_limit_blocks_retry_across_restart_and_restored_timer_survives_backup(self):
        self.policy["reasoning"].update(kind="codex", codex_home=str(self.root), argv=[sys.executable])
        with patch("agent_runtime.reasoning.Reasoning.preflight"):
            engine = self.start()
        event = b'{"type":"turn.failed","error":{"code":"rate_limit_exceeded","retry_after":300}}'
        call = subprocess.CompletedProcess([], 1, event, b"PRIVATE_PROVIDER_TEXT")
        now = int(time.time())
        engine.clock = lambda: now
        with patch("agent_runtime.reasoning.run", return_value=call) as dispatch:
            diagnostic = engine.tick()["diagnostic"]
            self.assertEqual(diagnostic["code"], "MODEL_OUTCOME_UNKNOWN")
            self.assertEqual(diagnostic["details"]["category"], "RATE_LIMIT")
            self.assertEqual(diagnostic["details"]["retry_at"], now + 300)
            self.assertNotIn("PRIVATE_PROVIDER_TEXT", json.dumps(diagnostic))
            decision = self.service.decision()
            retry = next(row for row in self.service.explain()["actions"] if row["id"] == "retry-effect")
            self.assertFalse(retry["enabled"])
            self.assertIn("cooldown", retry["condition"])
            with self.assertRaisesRegex(Closed, "cooldown"):
                action(self.run, "retry-effect", decision["pending_effect"])
            self.assertEqual(self.service.decision(), decision)
            now += 300
            with patch("agent_runtime.actions.Controller", lambda root: Controller(root, clock=lambda: now)):
                self.service.act("retry-effect", decision["decision_hash"], binding=decision["pending_effect"])
            action(self.run, "pause")
            archive, restored = self.root / "backup.zip", self.root / "copy"
            backup(self.run, archive)
            restore(archive, restored)
            self.assertEqual((self.run / COOLDOWN_FILE).read_bytes(), (restored / COOLDOWN_FILE).read_bytes())
            action(restored, "continue")
            resumed = Controller(restored, clock=lambda: now)
            now -= 1
            self.assertEqual(resumed.tick()["status"], "WAITING_EXTERNAL")
            dispatch.assert_called_once()
            now += 1
            self.assertEqual(resumed.tick()["status"], "BLOCKED_POLICY")
            self.assertEqual(dispatch.call_count, 2)
            self.assertEqual(RunService(restored).usage()["unknown_outcomes"], 2)


if __name__ == "__main__":
    unittest.main()
