"""Loopback review of the exact change before and after the owner decision."""
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest

from agent_runtime.controller import Controller
from agent_runtime.review import create_server
from agent_runtime.service import RunService
from runtime_support import InProcessProvider, build_product, goal, policy


class ReviewFlowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        product = root / "product"
        build_product(product)
        self.engine = Controller.start(root / "review", policy(product), goal(approval=True), trusted_local=True)
        self.engine.reasoning = InProcessProvider()
        self.service = RunService(self.engine.root)
        self.assertEqual(self.advance()["status"], "NEEDS_DECISION")

    def advance(self):
        for _ in range(50):
            status = self.engine.tick()
            if status["status"] != "RUNNING":
                return status
        self.fail("Controller did not reach a stop")

    def serve(self, callback=None):
        token = "local-review-only-" + "x" * 24
        server = create_server(self.engine.root, token, port=0, after_action=callback)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, timeout=2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(path, data=None, expected=200, *, authenticated=True):
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            try:
                headers = {"Content-Type": "application/json"}
                if authenticated:
                    headers["Authorization"] = "Bearer " + token
                body = json.dumps(data) if data is not None else None
                connection.request("POST" if body else "GET", path, body, headers)
                response = connection.getresponse()
                raw = response.read()
                self.assertEqual(response.status, expected, raw[:200])
                return raw if path == "/" else json.loads(raw)
            finally:
                connection.close()
        return request

    def test_operator_approval_records_authority_without_driving_then_shows_result(self):
        request = self.serve()
        self.assertNotIn(b"data-replay", request("/"))
        decision = request("/api/explain")["decision"]
        diff_path = "/api/diff/" + decision["decision_hash"]
        request(diff_path, expected=401, authenticated=False)
        self.engine.repo.text("config", "color.diff", "always")
        diff = request(diff_path)
        self.engine.repo.text("config", "--unset", "color.diff")
        self.assertEqual(diff["head"], decision["head"])
        self.assertEqual(diff["base"], decision["base"])
        self.assertNotIn("\x1b", diff["diff"])
        self.assertTrue(diff["diff"].endswith("\n"))
        self.assertIn("return 2", diff["diff"])
        approval = {name: decision[name] for name in ("binding", "decision_hash")}
        calls = len(self.engine.reasoning.calls)
        result = request("/api/approve", approval)
        self.assertEqual(result["status"], "RUNNING")
        self.assertIsNone(result["merge_sha"])
        self.assertIn("resume --state", request("/api/explain")["resume_command"])
        request("/api/approve", approval, 409)
        request(diff_path, expected=409)
        self.assertEqual(self.advance()["status"], "COMPLETED")
        report = request("/api/explain")
        archived = report["decision"]
        self.assertTrue(archived["archived"])
        self.assertFalse(archived["approvable"])
        self.assertNotIn("cancel", archived["actions"])
        self.assertIsNone(report["resume_command"])
        self.assertEqual(report["attempts"][-1]["merge_sha"], archived["merge_sha"])
        proof = archived["evidence"]["postmerge_evidence"]
        self.assertEqual(proof["head"], archived["merge_sha"])
        self.assertTrue(proof["cli"]["positive"]["passed"])
        self.assertEqual(request("/api/diff/" + archived["decision_hash"])["diff"], diff["diff"])
        self.assertEqual(len(self.engine.reasoning.calls), calls)

    def test_replay_callback_runs_only_after_the_exact_write_and_never_on_reads(self):
        calls = []

        def advance(name, result):
            calls.append((name, result["status"]))
            return self.advance()

        request = self.serve(advance)
        self.assertIn(b"data-replay", request("/"))
        decision = request("/api/explain")["decision"]
        approval = {name: decision[name] for name in ("binding", "decision_hash")}
        request("/api/approve", approval, 401, authenticated=False)
        request("/api/approve", {**approval, "binding": "0" * 64}, 409)
        self.assertEqual(calls, [])
        self.assertEqual(request("/api/approve", approval)["status"], "COMPLETED")
        request("/api/approve", approval, 409)
        self.assertEqual(request("/api/explain")["status"]["status"], "COMPLETED")
        self.assertEqual(calls, [("approve", "RUNNING")])

    def test_decline_records_cancellation_and_does_not_move_the_branch(self):
        calls = []

        def observe(name, result):
            calls.append((name, result["status"]))
            return result

        request = self.serve(observe)
        decision = request("/api/explain")["decision"]
        decline = {"action": "cancel", "binding": None, "decision_hash": decision["decision_hash"],
                   "reason": "Owner declined this change", "accept_duplicate_cost": False}
        self.assertEqual(request("/api/action", decline)["status"], "CANCELLED")
        request("/api/action", decline, 409)
        self.assertEqual(calls, [("cancel", "CANCELLED")])
        self.assertEqual(self.service.status()["product"]["base_ref_sha"], decision["base"])
        self.assertIsNone(self.service.status()["merge_sha"])
        self.assertEqual(request("/api/explain")["recent_actions"][-1]["reason"], decline["reason"])
