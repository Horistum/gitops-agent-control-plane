"""Loopback HTTP contract, controlled errors and a complete owner-reviewed local run."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest

from agent_pilot import cli as pilot
from agent_runtime.controller import Controller
from agent_runtime.doctor import diagnose
from agent_runtime.io import canonical, read_json
from agent_runtime.service import RunService

CLI = str(pilot.ROOT / "scripts" / "agentctl")
MODEL = "local-test"


class LocalAdapterTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.status = 200
        self.finish = "stop"
        self.data = read_json(pilot.EXAMPLE / "proposals.json")
        peer = self

        class Peer(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, body):
                self.send_response(peer.status)
                self.send_header("Content-Type", "application/json")
                if peer.status == 302:
                    self.send_header("Location", "/v1/models")
                self.end_headers()
                self.wfile.write(canonical(body))

            def do_GET(self):
                peer.calls.append((self.path, None, dict(self.headers)))
                self.reply({"data": [{"id": MODEL}]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                payload = json.loads(body["messages"][-1]["content"])
                peer.calls.append((self.path, body, dict(self.headers)))
                self.reply({"id": "local-request", "usage": {"prompt_tokens": 10, "completion_tokens": 3},
                            "choices": [{"finish_reason": peer.finish, "message": {
                                "content": json.dumps(peer.data[payload["phase"]])}}]})

        server = HTTPServer(("127.0.0.1", 0), Peer)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        self.argv = [CLI, "local-adapter", "--port", str(server.server_port)]
        self.reasoning = {"kind": "command", "protocol": 2, "model": MODEL, "argv": self.argv,
                          "check_argv": self.argv + ["--check"], "codex_home": "", "timeout": 30}

    def invoke(self, envelope, *args):
        return subprocess.run(self.argv + list(args), input=canonical(envelope),
                              capture_output=True, timeout=15)

    def test_readiness_checks_exact_model_and_refuses_redirects_without_a_turn(self):
        handshake = {"schema": "command-reasoning/check/v1", "model": MODEL}
        self.assertEqual(self.invoke({**handshake, "model": "unavailable"}, "--check").returncode, 2)
        self.status = 302
        self.assertEqual(self.invoke(handshake, "--check").returncode, 2)
        self.assertEqual(self.invoke(handshake, "--port", "0").returncode, 2)
        self.assertEqual(self.invoke(handshake).returncode, 2)
        self.assertEqual([x[0] for x in self.calls], ["/v1/models"] * 2)

    def test_truncation_cannot_be_accepted_as_structured_work(self):
        self.finish = "length"
        response = self.invoke({"schema": "command-reasoning/v2", "model": MODEL, "effect_id": "a" * 64,
                                "instructions": "Return JSON", "output_schema": {"type": "object"},
                                "input": {"phase": "discovery"}})
        self.assertEqual(response.returncode, 0, response.stderr)
        self.assertEqual(json.loads(response.stdout)["result"], {})
        self.assertEqual(len(self.calls), 1)

    def test_recorded_http_peer_exercises_real_command_transport_through_approval(self):
        # The test owns both ends and only returns reviewed source. Live runs require Podman.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            product = root / "product"
            base = pilot.build_product(product).resolve("main")
            policy, goal = pilot.configuration(product, self.reasoning, None, replay=True, review=True)
            readiness = diagnose(policy, goal)
            self.assertTrue(readiness["ready"], readiness)
            self.assertFalse(readiness["model_called"])
            self.assertEqual([call[0] for call in self.calls], ["/v1/models"])
            engine = pilot.advance(Controller.start(root / "state", policy, goal, trusted_local=True))
            service = RunService(engine.root)
            document = service.decision()
            self.assertEqual(document["status"], "NEEDS_DECISION", document["reason"])
            self.assertEqual(engine.repo.resolve("main"), base)
            service.approve(document["binding"], document["decision_hash"])
            pilot.verify_merge(pilot.advance(Controller.resume(engine.root)), base)
            self.assertEqual(service.usage()["reported_tokens"]["input_tokens"], 50)
            self.assertEqual(len(self.calls), 6)
            effects = set()
            for path, body, headers in self.calls[1:]:
                self.assertEqual(path, "/v1/chat/completions")
                self.assertEqual(body["model"], MODEL)
                self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
                self.assertFalse(body["stream"])
                self.assertNotIn("Authorization", headers)
                effects.add(headers["X-Client-Request-Id"])
            self.assertEqual(len(effects), 5)
