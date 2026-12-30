"""Operational model inputs and resumption with deterministic local peers."""
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from agent_runtime.actions import action
from agent_runtime.context import role_view
from agent_runtime.controller import Controller
from agent_runtime.io import Closed, Unavailable, canonical
from agent_runtime.store import Store
from control_plane_core import fingerprint
from runtime_support import InProcessProvider, build_product, goal, policy


class ContextDeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        product = self.root / "product"
        build_product(product)
        self.policy = policy(product)
        self.engine = Controller.start(self.root / "run", self.policy, goal(), trusted_local=True)
        self.peer = Mock()
        self.clock = 100

    def tick(self):
        self.engine = Controller(self.engine.root, reasoning=self.model, github=self.peer, clock=lambda: self.clock)
        return self.engine.tick()

    def prepare(self, phase, facts):
        engine = self.engine
        if phase != "discovery":
            engine.reasoning = InProcessProvider()
            engine.tick()
            self.assertEqual(engine.tick()["phase"], phase)
        def request(payload, result, index):
            if index == 1:
                result.update(verdict="need_context", requested_facts=facts,
                              requested_searches=["Test product"])
        self.model = InProcessProvider(request)
        self.peer.remote_base.return_value = engine.repo.resolve("main")

    def test_indexed_lookup_carries_symbols_without_duplicate_source(self):
        self.policy["context_mode"] = "indexed"
        engine = Controller.start(self.root / "indexed", self.policy, goal(), trusted_local=True)

        def ask(payload, result, index):
            if index == 1:
                result.update(verdict="need_context", requested_searches=["value"], requested_files=["app.py"])
        provider = InProcessProvider(ask)
        engine.reasoning = provider
        engine.tick()
        engine.tick()
        current = provider.calls[-1]
        hit = current["task"]["search_results"]["value"]["matches"][0]
        self.assertEqual(hit["symbol"], "value")
        self.assertEqual(list(current["sources"]), ["app.py"])
        self.assertIn("return 1", current["sources"]["app.py"]["content"])

    def test_partial_lookup_resumes_only_failed_read_after_restart(self):
        self.prepare("architect", ["pr:123", "pr:9"])
        self.peer.pull.side_effect = [{"number": 123}, Unavailable("limited", retry_after=90),
                                      Unavailable("limited", retry_after=90), {"number": 9}]
        self.assertEqual(self.tick()["status"], "WAITING_EXTERNAL")
        self.assertEqual(self.tick()["status"], "WAITING_EXTERNAL")
        self.assertEqual(self.peer.pull.call_count, 2)
        self.clock += 90
        self.assertEqual(self.tick()["status"], "WAITING_EXTERNAL")
        self.clock += 90
        self.assertEqual(self.tick()["status"], "RUNNING")
        self.assertEqual(self.peer.pull.call_args_list, [call(123), call(9), call(9), call(9)])
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(self.engine.state["model_calls"], 2)  # discovery + architect
        self.assertEqual(self.engine.task["turn"], 1)
        self.assertEqual(self.engine.task["context_rounds"], 1)
        self.assertEqual(self.tick()["status"], "RUNNING")
        payload = self.model.calls[-1]
        self.assertEqual(payload["task"]["external_facts"]["pr:9"]["number"], 9)
        self.assertTrue(any(q.startswith("README.md#") for q in payload["sources"]))
        self.assertNotIn("context_retrieval", payload["task"])
        self.assertNotIn("external_facts", self.engine.task)
        self.assertNotIn("search_results", self.engine.task)
        self.assertEqual(payload["authority"]["path_syntax"], "legacy-v1")
        self.assertEqual(payload["authority"]["critical_paths"], [])

    def crash_after_receipt(self):
        engine = self.engine
        engine.reasoning, engine.github = self.model, self.peer
        class Crash(BaseException):
            pass
        def crash(_identity):
            raise Crash()
        engine.store.after_receipt = crash
        with self.assertRaises(Crash):
            engine.tick()

    def test_discovery_receipt_replays_after_crash_before_lookup(self):
        self.prepare("discovery", ["pr:3"])
        self.peer.pull.side_effect = [Unavailable("limited"), {"number": 3}]
        self.crash_after_receipt()
        self.assertEqual(self.tick()["status"], "WAITING_EXTERNAL")
        self.clock += 60
        self.assertEqual(self.tick()["status"], "RUNNING")
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(self.engine.state["discovery"]["context_rounds"], 1)
        self.assertEqual(self.tick()["phase"], "baseline")
        self.assertEqual(self.model.calls[-1]["task"]["external_facts"]["pr:3"]["number"], 3)

    def test_changed_revision_cannot_reuse_lookup_or_pay_for_new_turn(self):
        self.prepare("architect", ["pr:8"])
        self.peer.pull.side_effect = Unavailable("limited")
        self.assertEqual(self.tick()["status"], "WAITING_EXTERNAL")
        store = Store(self.engine.root)
        store.state["task"]["head"] = "0" * 40
        store.save()
        self.clock += 60
        self.assertEqual(self.tick()["status"], "BLOCKED_POLICY")
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(self.peer.pull.call_count, 1)

    def test_owner_continuation_after_exhaustion_preserves_consumed_turn(self):
        self.prepare("architect", ["pr:8"])
        self.peer.pull.side_effect = Unavailable("limited")
        for _ in range(7):
            final = self.tick()
            self.clock = self.engine.state["technical_recovery"]["next_attempt"]
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(self.engine.state["diagnostic"]["code"], "TECHNICAL_RETRY_EXHAUSTED")
        action(self.engine.root, "continue")
        self.peer.pull.side_effect = [{"number": 8}]
        self.assertEqual(self.tick()["status"], "RUNNING")
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(self.engine.task["context_rounds"], 1)
        self.assertEqual(self.engine.task["external_facts"]["pr:8"]["number"], 8)

    def test_reconciliation_rejects_changed_identity_outside_summary(self):
        self.prepare("architect", ["pr:8"])
        self.crash_after_receipt()
        store = Store(self.engine.root)
        store.state["task"]["baseline"]["junit"]["executed_identities"][0] = "changed:test"
        store.save()
        with self.assertRaisesRegex(Closed, "frame changed"):
            action(self.engine.root, "reconcile-effect", store.state["pending"]["id"])

    def test_provider_denial_does_not_count_as_bad_model_request(self):
        self.prepare("architect", ["pr:2"])
        self.peer.pull.side_effect = Closed("Access denied")
        self.assertEqual(self.tick()["status"], "BLOCKED_POLICY")
        self.assertEqual(self.engine.task["feedback"], [])
        self.assertEqual(len(self.model.calls), 1)

    def test_invalid_fact_is_repairable_without_external_read(self):
        self.prepare("architect", ["pr:2", "issue:1"])
        self.assertEqual(self.tick()["status"], "RUNNING")
        self.peer.pull.assert_not_called()
        self.assertEqual(self.engine.task["feedback"][0]["kind"], "context_protocol")
        self.assertEqual(self.engine.task["context_rounds"], 1)
        self.assertNotIn("context_retrieval", self.engine.task)

    def test_large_suite_keeps_full_verification_outside_model_input(self):
        engine = self.engine
        engine.reasoning = InProcessProvider()
        observe = engine.verification.observe
        identities = [f"ServiceContract:test_validate_generated_record_{i:05d}" for i in range(10000)]
        def many_cases(*args, **kwargs):
            receipt = observe(*args, **kwargs)
            receipt["junit"]["executed_identities"].extend(identities)
            return receipt
        with patch.object(engine.verification, "observe", side_effect=many_cases):
            for _ in range(40):
                result = engine.tick()
                if result["status"] != "RUNNING":
                    break
        self.assertEqual(result["status"], "COMPLETED", result)
        actual = engine.state["archive"][0]["candidate_evidence"]
        self.assertEqual(actual["junit"]["executed_identities"][-10000:], identities)
        review = next(row for row in engine.reasoning.calls if row["phase"] == "reviewer")
        summary = review["task"]["candidate_evidence"]
        self.assertEqual(summary["junit"]["executed"], 10002)
        self.assertEqual(summary["observation_hash"], fingerprint(actual))
        self.assertLess(len(canonical(review)), 30000)

    def test_repair_feedback_and_proposals_are_bounded_and_revision_sensitive(self):
        failed = ["worker:test_" + str(i) for i in range(2000)]
        result = {"junit": {"failed_identities": failed, "details": {failed[0]: "sample failure"}},
                  "commands": [{"exit_code": 1, "stderr_diagnostic": "error" * 1000}], "passed": False}
        task = {"proposed_tests": {"edits": [{"path": "tests/t.py", "content": "private" * 100000}],
                                   "bindings": []},
                "feedback": [{"phase": "verify", "observation": result}] * 20,
                "plan": ["private planning"], "test_design": ["private design"]}
        original = copy.deepcopy(task)
        view = role_view(task, "developer")
        self.assertLess(len(canonical(view)), 30000)
        self.assertNotIn(b"privateprivate", canonical(view))
        observation = view["feedback"][-1]["observation"]
        self.assertIn(b"sample failure", canonical(observation))
        self.assertGreater(observation["junit"]["failed_identities"]["omitted"], 0)
        self.assertEqual(task, original)
        failed[-1] = "worker:replacement"
        self.assertNotEqual(view, role_view(task, "developer"))
        challenge = role_view(task, "challenge_review")
        self.assertFalse(challenge["feedback"])
        self.assertNotIn("feedback_hash", challenge)
        self.assertNotIn("plan", challenge)
        self.assertNotIn("test_design", challenge)
