"""Proposal phases must be able to reach observed evidence without pre-claiming it."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_runtime.context import role_view, summarize_mismatch
from agent_runtime.controller import Controller
from agent_runtime.explain import explanation_document
from agent_runtime.io import canonical
from agent_runtime.planning import replan_minimum
from agent_runtime.reasoning import Reasoning
from agent_runtime.usage import usage_report
from runtime_support import InProcessProvider, build_product, goal, policy, proposal


class ProposalDeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        product = root / "product"
        build_product(product)
        config = policy(product)
        config.update(adaptive_agent_graph=True, challenge=False)
        config["limits"].update(model_calls=10, context_rounds=4, repairs=2)
        self.engine = Controller.start(root / "state", config, goal(approval=True), trusted_local=True)

    def drive(self, provider):
        for _ in range(32):
            # Reopen at every transition to exercise the durable request and feedback.
            self.engine = Controller(self.engine.root, reasoning=provider)
            status = self.engine.tick()
            if status["status"] != "RUNNING":
                return status
        self.fail("No bounded stop")

    def test_codex_contract_requests_bindings_before_observation(self):
        def transport(argv, **kwargs):
            envelope = json.loads(kwargs["data"])
            phase = envelope["input"]["phase"]
            instructions = envelope["instructions"]
            if phase == "tester":
                self.assertIn("Supply bindings now, before execution", instructions)
                self.assertIn("new_behavior", instructions)
                self.assertNotIn("to observed JUnit", instructions)
                self.assertNotIn("independent_baseline", envelope["input"]["task"])
            if phase == "reviewer":
                self.assertIn("acceptance_evidence", instructions)
                self.assertTrue(envelope["input"]["task"]["candidate_evidence"]["passed"])
            output = Path(argv[argv.index("--output-last-message") + 1])
            output.write_bytes(canonical(proposal(envelope["input"])))
            return subprocess.CompletedProcess(argv, 0, b'{"type":"turn.completed","usage":{}}\n', b'')

        provider = Reasoning({"kind": "codex", "argv": ["codex"], "model": "",
                              "codex_home": "/fixture", "timeout": 1})
        with patch("agent_runtime.reasoning.run", side_effect=transport), patch.object(provider, "prepare"):
            status = self.drive(provider)
        self.assertEqual(status["status"], "NEEDS_DECISION", status)
        self.assertEqual(self.engine.state["model_calls"], 5)

    def test_local_facts_repair_then_search_limit_are_not_provider_protocol_errors(self):
        def repeat(payload, result, index):
            if payload["phase"] != "tester":
                return
            result.update(verdict="need_context", bindings=[])
            if index == 4:
                result.update(requested_facts=["future-report", "runner", "base-result"])
                return
            result["findings"] = [{"kind": "evidence", "severity": "low", "description": "Missing report"}]
            if index == 5:
                result.update(verdict="fix")
            else:
                result["requested_searches"] = [f"private-literal-{index}"]
                if index == 9:
                    result["requested_searches"].append("another term")

        provider = InProcessProvider(repeat)
        status = self.drive(provider)
        self.assertEqual(status["status"], "BLOCKED_POLICY", status)
        self.assertEqual(status["phase"], "await_human")
        self.assertEqual(status["diagnostic"]["code"], "CONTEXT_LIMIT")
        detail = status["diagnostic"]["details"]
        self.assertEqual((detail["repairs_used"], detail["context_requests"]), (1, 4))
        self.assertEqual(detail["last_round"], {"kind": "need_context", "files": 0, "searches": 2,
                                                "facts": 0, "unsubmitted_edits": 1})
        self.assertNotIn(b"private-literal", canonical(status["diagnostic"]))
        usage = usage_report(self.engine.store)
        self.assertEqual((usage["recorded_calls"], usage["reserved_calls"], usage["protocol_errors"]), (9, 9, 0))
        tester = [call for call in provider.calls if call["phase"] == "tester"]
        self.assertEqual([x["retrieval"]["context_followups_remaining"] for x in tester], [3, 2, 3, 2, 1, 0])
        self.assertEqual(tester[1]["task"]["feedback"][-1]["kind"], "context_protocol")
        self.assertEqual(tester[2]["task"]["repairs"], 1)
        self.assertNotIn("proposed_tests", self.engine.task)
        self.assertFalse(self.engine.task["approvable"])
        report = explanation_document(self.engine.store)
        self.assertIsNone(report["next_action"])
        replan = next(action for action in report["actions"] if action["id"] == "replan")
        self.assertIn("Remaining model calls: 1", replan["condition"])
        self.assertIn("Minimum needed: 5", replan["condition"])

    def test_context_round_is_distinct_from_a_test_submission(self):
        def ask(payload, result, index):
            if payload["phase"] == "tester" and not payload["task"].get("context_rounds"):
                self.assertFalse(payload["retrieval"]["pr_facts_available"])
                result.update(verdict="need_context", requested_files=["tools/test.py"])
                result["edits"][0]["content"] = "must never run"

        provider = InProcessProvider(ask)
        status = self.drive(provider)
        self.assertEqual(status["status"], "NEEDS_DECISION", status)
        self.assertNotIn("context_activity", self.engine.task)
        second = [call for call in provider.calls if call["phase"] == "tester"][1]
        self.assertIn("content", second["sources"]["tools/test.py"])
        self.assertNotIn("proposed_tests", second["task"])
        self.assertEqual(self.engine.task["independent_baseline"]["junit"]["failed_identities"], ["TASK1:test_value"])
        self.assertTrue(self.engine.task["candidate_evidence"]["passed"])
        self.assertNotIn("merge_sha", self.engine.task)
        self.assertEqual(replan_minimum(self.engine.state), 4)

    def test_repeated_unavailable_facts_count_the_triggering_response(self):
        def repeat(payload, result, index):
            if payload["phase"] == "tester":
                result.update(verdict="need_context", requested_facts=["pr:1"])

        provider = InProcessProvider(repeat)
        status = self.drive(provider)
        self.assertEqual(status["status"], "BLOCKED_POLICY", status)
        self.assertIn("no progress", status["reason"])
        detail = status["diagnostic"]["details"]
        self.assertEqual((detail["invalid_requests"], detail["rounds_used"]), (3, 3))
        self.assertEqual(detail["provider_protocol_errors"], 0)
        self.assertEqual(detail["last_round"]["facts"], 1)
        feedback = provider.calls[-1]["task"]["feedback"][-1]
        self.assertIn("no GitHub context provider", feedback["detail"])

    def test_mismatched_identity_is_visible_to_tester_before_replacement(self):
        seen = []

        def propose(payload, result, index):
            if payload["phase"] == "tester":
                seen.append(payload["task"])
                if len(seen) == 1:
                    result["bindings"][0]["test_id"] = "Wrong:test_name"

        status = self.drive(InProcessProvider(propose))
        self.assertEqual(status["status"], "NEEDS_DECISION", status)
        self.assertEqual(len(seen), 2)
        self.assertNotIn("proposed_tests", seen[1])
        feedback, = seen[1]["feedback"]
        self.assertEqual(feedback["phase"], "independent_baseline")
        mismatch = feedback["test_mismatch"]
        self.assertEqual(mismatch["bindings_not_executed"]["sample"], ["Wrong:test_name"])
        self.assertEqual(mismatch["unexpected_failures"]["sample"], ["TASK1:test_value"])
        self.assertEqual(feedback["observation"]["exit_codes"], [1])
        self.assertEqual(self.engine.task["repairs"], 1)
        self.assertEqual(self.engine.task["frozen_tests"]["bindings"][0]["test_id"], "TASK1:test_value")
        self.assertTrue(self.engine.task["candidate_evidence"]["passed"])

    def test_negative_control_feedback_is_bounded_and_role_specific(self):
        mismatch = summarize_mismatch({"unexpected_failures": {f"Case:test_{n}" for n in range(5000)}})
        task = {"feedback": [{"phase": "reviewer", "summary": "private-review"},
                             {"phase": "independent_baseline", "test_mismatch": mismatch}]}
        view = role_view(task, "tester")
        self.assertLess(len(canonical(view)), 2000)
        self.assertNotIn(b"private-review", canonical(view))
        sample = view["feedback"][0]["test_mismatch"]["unexpected_failures"]
        self.assertGreater(sample["omitted"], 0)
        self.assertEqual(len(sample["sample"]) + sample["omitted"], 5000)
        for phase in ("developer", "challenge_review", "reviewer"):
            self.assertNotIn(b"test_mismatch", canonical(role_view(task, phase)))
