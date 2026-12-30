#!/usr/bin/env python3
"""Verify pinned Linux Codex binaries using empty homes and a loopback Responses fixture."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_runtime.codex_limits import read_limits
from agent_runtime.contracts import ROLE_SCHEMAS
from agent_runtime.io import Unavailable, isolated_environment, run
from agent_runtime.reasoning import Reasoning
from agent_worker.capabilities import inspect_cli


SCHEMAS = {
    "0.153.4": "2af3f81b7de53f1b1bc7ce6e7349288b200ecf6f6c59405d632cf6ca1d5be1d0",
    "0.180.0": "774e9f02543e5a153e5d31843476cd290151e089d35e7568ad2669913696637d",
}
PROPOSAL = {"verdict": "ready", "summary": "Local response", "risk": "low", "edits": [],
            "requested_files": [], "requested_searches": [], "requested_facts": [], "findings": [],
            "acceptance_evidence": []}


class ResponsesFixture(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if (self.path != "/v1/responses" or "Authorization" in self.headers
                or body["text"]["format"]["schema"] != ROLE_SCHEMAS["developer"]
                or "local-test-input" not in json.dumps(body["input"])):
            self.send_error(400)
            return
        self.server.requests += 1
        if self.server.requests > 1:
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"private fixture error"}}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        usage = {"input_tokens": 13, "input_tokens_details": {"cached_tokens": 3},
                 "output_tokens": 5, "output_tokens_details": {"reasoning_tokens": 2}, "total_tokens": 18}
        message = {"type": "message", "id": "msg-test", "role": "assistant",
                   "content": [{"type": "output_text", "text": json.dumps(PROPOSAL)}]}
        for event in ({"type": "response.created", "response": {"id": "resp-test"}},
                      {"type": "response.output_item.done", "item": message},
                      {"type": "response.completed", "response": {"id": "resp-test", "usage": usage}}):
            self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")


def check_exec(adapter, server):
    def local_run(argv, **kwargs):
        # Exercise the actual process, flags, stdin, schema, JSONL and output file.
        # Replace the provider before launching. Never fall back to hosted inference.
        args = list(argv)
        args[args.index('model_provider="openai"')] = 'model_provider="fixture"'
        settings = ['model_providers.fixture.name="Fixture"',
                    f'model_providers.fixture.base_url="http://127.0.0.1:{server.server_port}/v1"',
                    'model_providers.fixture.wire_api="responses"', "model_providers.fixture.request_max_retries=0",
                    "model_providers.fixture.stream_max_retries=0", "analytics.enabled=false",
                    "check_for_update_on_startup=false"]
        args[-1:-1] = [part for setting in settings for part in ("-c", setting)]
        return run(args, **kwargs)

    payload = {"phase": "developer", "goal": "local-test-input"}
    with patch("agent_runtime.reasoning.run", local_run):
        value = adapter.execute(payload)
        if (value.get("result") != PROPOSAL
                or value.get("usage") != {"input_tokens": 13, "output_tokens": 5, "cached_input_tokens": 3}
                or value["provider"]["codex_usage_details"]["reasoning_output_tokens"] != 2):
            raise SystemExit("Structured turn or token accounting mismatch")
        try:
            adapter.execute(payload)
        except Unavailable as exc:
            expected = {"category": "RATE_LIMIT", "http_status": 429, "limit_kind": "unspecified"}
            if (any(exc.details.get(k) != v for k, v in expected.items())
                    or "private fixture error" in str(exc) + repr(exc.details)):
                raise SystemExit("Unexpected diagnosis of HTTP 429")
        else:
            raise SystemExit("HTTP 429 did not stop the model call")
    if server.requests != 2:
        raise SystemExit("Expected exactly two local requests with no retries")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", choices=SCHEMAS)
    version = parser.parse_args().version
    with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, isolated_environment(home), clear=True):
        os.environ["CODEX_HOME"] = home
        config = {"kind": "codex", "argv": ["codex"], "codex_home": home, "model": "fixture-test", "timeout": 30}
        report = inspect_cli(config["argv"], "codex-cli " + version, SCHEMAS[version])
        print(json.dumps(report, indent=2))
        adapter = Reasoning(config)
        adapter.preflight()
        if read_limits(config)["status"] != "login_required":
            raise SystemExit("Unexpected unauthenticated account/rateLimits/read response")
        with ThreadingHTTPServer(("127.0.0.1", 0), ResponsesFixture) as server:
            server.requests = 0
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                check_exec(adapter, server)
            finally:
                server.shutdown()
                worker.join()
        print(f"Codex {version} passed. App-server schema, permissions, login required, "
              "loopback structured exec, usage and HTTP 429. No hosted model or account used.")


if __name__ == "__main__":
    main()
