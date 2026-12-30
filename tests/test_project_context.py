"""One real local Git project, a trusted fixture verifier and an in-process model peer."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.controller import Controller
from agent_runtime.git import GitRepository
from agent_runtime.project_context import (
    PLAN_SEED_BYTES, PLAN_SEED_FILES, downstream_roles, is_project, project_seeds, read_sources,
)
from agent_runtime.store import Store
from agent_runtime.verification import Verification
from runtime_support import build_product, goal, policy, proposal


class Peer:
    def __init__(self, ask=None):
        self.ask = ask
        self.calls = []

    def execute(self, payload):
        self.calls.append(payload)
        # Reuse the normal fixture's response contract without supplying the
        # fixture path as controller context.
        result = proposal({**payload, "task": {**payload["task"], "context": ["app.py"]}})
        if self.ask and self.ask(payload):
            result.update(verdict="need_context", requested_files=["README.md"])
        return {"result": result, "usage": {}}


class ProjectContextTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.product = self.root / "product"
        build_product(self.product)
        config = policy(self.product)
        self.verify = Verification(config["execution"].copy())
        config.update(context_mode="indexed", path_syntax="segments-v2", auto_merge_ceiling="none",
                      project_workflow={"review_code": False},
                      allowed_paths=["app.py"], adaptive_agent_graph=True, challenge=False)
        config["execution"].update(kind="podman", image="example.invalid/test@sha256:" + "a" * 64)
        self.config = config
        self.goal = goal(approval=True)
        self.goal["items"][0].update(context=[], risk="medium")

    def start(self, ask=None, *, calls=20, tokens=None):
        limits = self.config["limits"]
        limits["model_calls"] = calls
        if tokens:
            limits["tokens"] = dict(total=tokens, limits={}, overhead=10000, output_reserve=2000)
        with patch.object(Verification, "preflight"):
            self.engine = Controller.start(self.root / "run", self.config, self.goal)
        self.peer = Peer(ask)
        self.engine.reasoning = self.peer
        self.engine.verification = self.verify

    def stop(self):
        for _ in range(32):
            result = self.engine.tick()
            if result["status"] != "RUNNING":
                return result
        self.fail("No bounded stop")

    def test_planners_start_with_exact_files_and_developer_keeps_them_after_lookup(self):
        self.start(lambda p: p["phase"] == "developer" and not p["task"].get("context_rounds"))
        result = self.stop()
        self.assertEqual(result["status"], "NEEDS_DECISION", result)
        self.assertEqual([p["phase"] for p in self.peer.calls],
                         ["discovery", "architect", "test_design", "developer", "developer",
                          "tester", "reviewer", "architect_accept"])
        first, *plan, lookup, tester, review, accept = self.peer.calls
        self.assertEqual(first["sources"], {})
        self.assertIn("inventory", first["retrieval"])
        for request in [*plan, lookup]:
            self.assertIn("return 1", request["sources"]["app.py"]["content"])
        self.assertIn("content", lookup["sources"]["README.md"])
        self.assertNotIn("app.py", lookup["memory"]["sources"])
        self.assertIn("observed_bytes", self.engine.task["memory"]["developer"]["sources"]["app.py"])
        for request in [tester, review, accept]:
            self.assertIn("return 2", request["sources"]["app.py"]["content"])
            self.assertNotIn("README.md", request["sources"])

    def test_reviewer_repair_uses_fresh_git_excerpts_and_rerun_evidence(self):
        padding = "\n" * 6 + "def unmodified():\n" + "    # unrelated details\n" * 360 + "    return None\n"
        app = self.product / "app.py"
        app.write_text(app.read_text() + padding)
        GitRepository(self.product, "main").command("commit", "-am", "Add unrelated function")
        self.start()
        execute = self.peer.execute

        def propose(payload):
            output = execute(payload)
            result = output["result"]
            if payload["phase"] == "developer":
                value = "int(2)" if payload["task"]["repairs"] else "2"
                result["edits"][0]["content"] = f"def value():\n    return {value}\n" + padding
            elif payload["phase"] == "reviewer" and not payload["task"]["repairs"]:
                result.update(verdict="fix", summary="Check the return type")
            return output

        with patch.object(self.peer, "execute", side_effect=propose):
            status = self.stop()
        self.assertEqual(status["status"], "NEEDS_DECISION", status)
        first, repair, review, accept = self.peer.calls[-4:]
        self.assertEqual([p["phase"] for p in (first, repair, review, accept)],
                         ["reviewer", "developer", "reviewer", "architect_accept"])
        self.assertIn(padding, first["sources"]["app.py"]["content"])
        self.assertNotEqual(first["task"]["head"], status["head"])
        for request in (review, accept):
            change = request["retrieval"]["change_review"]
            self.assertEqual(change["focused_files"], ["app.py"])
            self.assertIn("-    return 1", change["modified_patch"])
            self.assertIn("+    return int(2)", change["modified_patch"])
            self.assertIn("return int(2)", request["sources"]["app.py#L1-L8"]["content"])
            self.assertEqual(request["sources"]["tests/test_task_1.py"], first["sources"]["tests/test_task_1.py"])
            self.assertEqual(request["task"]["candidate_evidence"]["head"], status["head"])
            self.assertTrue(request["task"]["acceptance"]["passed"])
            self.assertFalse(request["memory"])

    def test_seed_scope_excludes_broad_patterns_reserved_and_protected_paths(self):
        paths = ["module" + str(i) for i in range(10)]
        self.config.update(allowed_paths=["src/**", "tools/test.py", ".github/actions", *paths])
        state = {"policy": self.config, "goal": self.goal}
        self.assertTrue(is_project(state))
        advanced = dict(self.config)
        advanced.pop("project_workflow")
        self.assertFalse(is_project({**state, "policy": advanced}))
        self.assertFalse(is_project({**state, "external_budget": True}))
        self.assertFalse(is_project({**state, "goal": goal(two=True)}))
        self.assertFalse(is_project({**state, "policy": policy(self.product)}))
        seed, limit = project_seeds(self.config, {}, "architect", {}, [])
        self.assertEqual(seed, paths[:PLAN_SEED_FILES])
        self.assertEqual(limit, PLAN_SEED_BYTES)
        requested, limit = project_seeds(self.config, {"requested_files": ["README.md"]},
                                         "architect", {}, [])
        self.assertEqual(requested, [])
        self.assertEqual(limit, self.config["limits"]["context_bytes"])

    def test_full_source_reclaims_duplicate_excerpt_slot_and_bytes(self):
        repo = GitRepository(self.product, "main")
        head = repo.resolve("main")
        size = sum((self.product / p).stat().st_size for p in ("app.py", "README.md"))
        paths = ["app.py", "app.py#L1-L2", "README.md"]
        for count in (2, 3):
            sources, omitted = read_sources(repo, head, paths[:count], paths[count:], size)
            self.assertEqual(list(sources), ["app.py", "README.md"])
            self.assertIn("content", sources["README.md"])
            self.assertFalse(omitted)
        sources, _ = read_sources(repo, head, ["app.py", "app.py#L1-L1"], [], 16)
        self.assertTrue(sources["app.py"]["omitted"])
        self.assertIn("excerpt", sources["app.py#L1-L1"])

    def test_spare_call_protection_does_not_skip_required_roles(self):
        self.start(calls=7)
        status = self.stop()
        self.assertEqual(status["status"], "NEEDS_DECISION", status)
        self.assertEqual(len(self.peer.calls), 7)
        for request in self.peer.calls:
            self.assertEqual(request["retrieval"]["context_followups_remaining"], 0)

    def test_no_followup_can_consume_last_required_call(self):
        self.start(lambda p: p["phase"] == "developer", calls=7)
        status = self.stop()
        self.assertEqual(status["diagnostic"]["code"], "MODEL_BUDGET_EXHAUSTED", status)
        self.assertEqual([c["phase"] for c in self.peer.calls],
                         ["discovery", "architect", "test_design", "developer"])
        self.assertEqual(self.engine.state["model_calls"], 4)
        self.assertIsNone(self.engine.state["pending"])

    def test_review_floor_blocks_a_followup_before_reservation_or_dispatch(self):
        # A first pass fits, an extra discovery turn would consume the reserve.
        self.start(lambda p: True, tokens=101000)
        self.engine.tick()
        self.assertEqual(self.peer.calls[0]["retrieval"]["context_followups_remaining"], 0)
        ledger = self.engine.store.token_budget
        before = ledger.report()
        status = self.engine.tick()
        self.assertEqual(status["diagnostic"]["code"], "TOKEN_BUDGET_EXHAUSTED", status)
        details = self.engine.state["diagnostic"]["details"]
        self.assertGreater(details["estimated"], before["remaining"])
        self.assertEqual(details["role"], "discovery")
        self.assertEqual(ledger.report(), before)
        self.assertEqual(len(self.peer.calls), 1)
        self.assertIsNone(self.engine.state["pending"])

    def test_repeated_request_after_identical_delivery_stops_without_another_turn(self):
        self.start(lambda p: p["phase"] == "architect")
        status = self.stop()
        self.assertIn("no progress", status["reason"])
        self.assertEqual([p["phase"] for p in self.peer.calls],
                         ["discovery", "architect", "architect", "architect"])
        self.assertEqual(status["diagnostic"]["details"]["context_requests"], 3)

    def test_risk_escalation_and_frozen_tests_count_only_required_route(self):
        self.config["challenge"] = True
        state = {"policy": self.config, "goal": self.goal,
                 "task": {"risk": "high", "risk_gate_return": "verify", "frozen_tests": {"edits": []}}}
        self.assertEqual(downstream_roles(state, "test_design"),
                         ["chief_plan", "reviewer", "challenge_review", "architect_accept", "chief_accept"])
        state["task"].update(risk_gate_return="developer", frozen_tests=None)
        self.assertEqual(downstream_roles(state, "test_design"),
                         ["chief_plan", "developer", "tester", "reviewer", "challenge_review",
                          "architect_accept", "chief_accept"])

    def test_crash_replay_uses_original_capacity_hint_even_after_charge(self):
        self.start(calls=8, tokens=320000)

        class Crash(BaseException):
            pass

        def fail(_):
            raise Crash()

        self.engine.store.after_receipt = fail
        with self.assertRaises(Crash):
            self.engine.tick()
        root = self.engine.root
        pending = Store(root).state["pending"]
        self.assertEqual(pending["request"]["payload"]["retrieval"]["context_followups_remaining"], 1)
        recovered = Controller(root, reasoning=self.peer)
        self.assertEqual(recovered.tick()["phase"], "baseline")
        self.assertEqual(recovered.state["model_calls"], 1)
        self.assertEqual(len(self.peer.calls), 1)
        self.assertIn(pending["id"], recovered.state["receipts"])
        self.assertIsNone(recovered.state["pending"])
