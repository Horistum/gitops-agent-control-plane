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
from agent_runtime.contracts import ROLE_SCHEMAS, SCOPED_SCHEMAS, response_schema
from agent_runtime.io import Unavailable, canonical, isolated_environment, run
from agent_runtime.project_checks import add_contract
from agent_runtime.prompts import PROJECT_PROFILE
from agent_runtime.reasoning import Reasoning, provider_request
from agent_worker.capabilities import inspect_cli


SCHEMAS = {
    "0.153.4": "2af3f81b7de53f1b1bc7ce6e7349288b200ecf6f6c59405d632cf6ca1d5be1d0",
    "0.180.0": "774e9f02543e5a153e5d31843476cd290151e089d35e7568ad2669913696637d",
}
READY = {"verdict": "ready", "summary": "Local response", "risk": "low",
         "requested_files": [], "requested_searches": [], "requested_facts": [], "findings": [],
         "acceptance_evidence": []}
LEGACY = {"phase": "developer", "goal": "local-test-input",
          "sources": {"file.py": {"content": "untrusted fixture marker"}}}
FINAL_TEST = {"phase": "tester", "goal": "local-test-input",
              "retrieval": {"final_test_turn": True, "context_followups_remaining": 0}}
FINAL_PLAN = {"phase": "architect", "goal": "local-test-input",
              "retrieval": {"edit_protocol": "regions/v1", "final_architect_turn": True,
                            "context_followups_remaining": 0}}
GUARDED_TEST = {**FINAL_TEST, "retrieval": {**FINAL_TEST["retrieval"],
                "independent_checks": {"version": "unittest/v1"}, "codex_profile": PROJECT_PROFILE}}
GUARDED_REVIEW = {"phase": "reviewer", "goal": "local-test-input",
                  "retrieval": {"independent_checks": {"version": "unittest/v1", "observed": []},
                                "codex_profile": PROJECT_PROFILE}}
DATA_TEST = {**FINAL_TEST, "retrieval": {**FINAL_TEST["retrieval"], "codex_profile": PROJECT_PROFILE}}
add_contract({"policy": {"project_workflow": {"independent_checks": "unittest/v1", "quality_control": "v2"},
                         "test_paths": ["tests/test_data.py"]},
              "goal": {"items": [{"acceptance": [{"id": "AC-1", "kind": "behavior"}]}]},
              "task": {"check_boundaries": {"architect": "stored"}}}, DATA_TEST)
REGION = {"id": "0123456789abcdef", "path": "app.py", "content": "value = 1\n",
          "first_line": 1, "line_count": 1, "new_file": False, "whole_file": False}
# Exercise both contracts through the actual CLI. The final request must fail
# once, without a retry or the provider's raw error entering the diagnosis.
CASES = (
    (LEGACY, ROLE_SCHEMAS["developer"], {**READY, "edits": []}),
    ({"phase": "architect", "goal": "local-test-input", "retrieval": {"edit_protocol": "regions/v1"},
      "sources": {"app.py": {"content": REGION["content"] + "print(value)\n"}}},
     SCOPED_SCHEMAS["architect"],
     {**READY, "working_set": ["app.py"], "steps": ["Change the value."],
      "anchors": [{"path": "app.py", "original": REGION["content"]}]}),
    ({"phase": "developer", "goal": "local-test-input",
      "retrieval": {"edit_protocol": "regions/v1", "editable_regions": [REGION]}},
     SCOPED_SCHEMAS["developer"],
     {**READY, "replacements": [{"id": REGION["id"], "content": "value = 2\n", "delete_file": False}]}),
    (FINAL_PLAN, response_schema(FINAL_PLAN),
     {**READY, "verdict": "blocked", "summary": "Missing source", "working_set": [], "steps": [], "anchors": []}),
    (FINAL_TEST, response_schema(FINAL_TEST),
     {**READY, "verdict": "blocked", "summary": "Missing AC-1 fixture", "edits": [], "bindings": []}),
    (GUARDED_TEST, response_schema(GUARDED_TEST),
     {**READY, "data_boundary": "stored", "edits": [], "bindings": [],
      "probes": [{"criterion_id": "AC-1", "kind": "malformed", "helper": "check_fixture",
                  "base_failures": ["wrong_type", "invalid_value"]}]}),
    (DATA_TEST, response_schema(DATA_TEST),
     {**READY, "data_boundary": "stored", "edits": [], "bindings": [],
      "probes": [{"criterion_id": "AC-1", "kind": "boundary", "helper": "check_limit", "base_failures": []},
                 {"criterion_id": "AC-1", "kind": "malformed", "helper": "check_records",
                  "base_failures": ["missing", "wrong_type", "invalid_value", "duplicate",
                                    "conflict", "compatible"]}]}),
    (GUARDED_REVIEW, response_schema(GUARDED_REVIEW),
     {**READY, "data_boundary": "stored", "checked_probes": []}),
    ({**LEGACY, "retrieval": {"codex_profile": PROJECT_PROFILE}},
     ROLE_SCHEMAS["developer"], {**READY, "edits": []}),
    (LEGACY, ROLE_SCHEMAS["developer"], None),
)


# Two provider responses within a single CLI turn. The first attempts an
# unavailable tool, the second is valid but must never override a known attempt.
ATTEMPT = {**CASES[1][0], "retrieval": {**CASES[1][0]["retrieval"],
                                      "codex_profile": PROJECT_PROFILE, "context_followups_remaining": 1}}
TOOL = "fixture_not_available"
DESIGN = {"phase": "test_design", "goal": "local-test-input",
          "retrieval": {"codex_profile": PROJECT_PROFILE, "context_followups_remaining": 1}}


def _prompt_bytes(body):
    return len(canonical({k: body[k] for k in ("instructions", "input", "tools", "text") if k in body}))


class ResponsesFixture(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        index = self.server.requests
        self.server.requests += 1
        attempt = index - len(CASES)
        if 0 <= attempt < 2 * len(self.server.attempts):
            payload, proposal, tool, expected = self.server.attempts[attempt // 2]
            schema = response_schema(payload)
            outputs = [item for item in body.get("input", [])
                       if item["type"] in ("function_call", "function_call_output")]
            types = ["function_call", "function_call_output"] if attempt % 2 else []
            if (body.get("tools") or [item["type"] for item in outputs] != types
                    or (outputs and expected is not None and (
                        outputs[0].get("name") != tool or outputs[0].get("arguments") != "{}"
                        or any(item.get("call_id") != "call_fixture" for item in outputs)
                        or outputs[1].get("output") != expected))):
                self.send_error(400)
                return
        elif attempt < 0:
            payload, schema, proposal = CASES[index]
        else:
            self.send_error(400)
            return
        prompt = [part.get("text", "") for item in body["input"] if item.get("role") == "user"
                  for part in item.get("content", [])]
        if (self.path != "/v1/responses" or "Authorization" in self.headers
                or body["text"]["format"]["schema"] != schema
                or not any(canonical(payload).decode() in text for text in prompt)):
            self.send_error(400)
            return
        if index == 0:
            self.server.original_size = _prompt_bytes(body)
        if payload.get("retrieval", {}).get("codex_profile") == PROJECT_PROFILE:
            # One CLI sends instructions separately, another as a developer item.
            trusted = [body.get("instructions", "")]
            trusted += [part.get("text", "") for item in body["input"] if item.get("role") == "developer"
                        for part in item.get("content", [])]
            brief = provider_request(payload)["instructions"]
            if (sum(text.count(brief) for text in trusted) != 1
                    or any("untrusted fixture marker" in text for text in trusted)
                    or any(brief in text for text in prompt)):
                self.send_error(400)
                return
            if attempt < 0:
                self.server.project_size = _prompt_bytes(body)
        if proposal is None:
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
                   "content": [{"type": "output_text", "text": json.dumps(proposal)}]}
        if attempt >= 0 and attempt % 2 == 0:
            message = {"type": "function_call", "name": tool, "call_id": "call_fixture",
                       "arguments": "{}", "status": "completed", "id": "fc_1"}
        for event in ({"type": "response.created", "response": {"id": "resp-test"}},
                      {"type": "response.output_item.done", "item": message},
                      {"type": "response.completed", "response": {"id": "resp-test", "usage": usage}}):
            self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")


def check_exec(adapter, server, version):
    server.attempts = [(ATTEMPT, CASES[1][2], TOOL, None)]
    if version == "0.180.0":
        # A function_call is an unsupported payload for the native search
        # handler. The CLI reports a lone start even though it aborted the call.
        server.attempts = [(ATTEMPT, CASES[1][2], TOOL, "unsupported call: " + TOOL),
                           (DESIGN, {**READY, "scenarios": []}, "tool_search", "aborted")]

    def local_run(argv, **kwargs):
        # Exercise the actual process, flags, stdin, schema, JSONL and output file.
        # Replace the provider before launching. Never fall back to hosted inference.
        args = list(argv)
        if args == adapter.config["argv"] + ["--version"]:
            return run(args, **kwargs)
        args[args.index('model_provider="openai"')] = 'model_provider="fixture"'
        settings = ['model_providers.fixture.name="Fixture"',
                    f'model_providers.fixture.base_url="http://127.0.0.1:{server.server_port}/v1"',
                    'model_providers.fixture.wire_api="responses"', "model_providers.fixture.request_max_retries=0",
                    "model_providers.fixture.stream_max_retries=0", "analytics.enabled=false",
                    "check_for_update_on_startup=false"]
        args[-1:-1] = [part for setting in settings for part in ("-c", setting)]
        result = run(args, **kwargs)
        if server.requests == len(CASES) + 4:
            events = [json.loads(line) for line in result.stdout.splitlines()]
            calls = [e for e in events if e.get("item", {}).get("type") == "tool_call"]
            if (len(calls) != 1 or calls[0]["type"] != "item.started"
                    or calls[0]["item"].get("tool") != "tool_search"
                    or set(calls[0]["item"]) != {"id", "type", "tool"}
                    or calls[0] != events[-2] or events[-1]["type"] != "turn.completed"):
                raise SystemExit("Unexpected aborted search event sequence")
        return result

    with patch("agent_runtime.reasoning.run", local_run):
        for payload, _, proposal in CASES[:-1]:
            value = adapter.execute(payload)
            if (value.get("result") != proposal
                    or value.get("usage") != {"input_tokens": 13, "output_tokens": 5, "cached_input_tokens": 3}
                    or value["provider"]["codex_usage_details"]["reasoning_output_tokens"] != 2):
                raise SystemExit(f"Structured {payload['phase']} turn or token accounting mismatch")
        try:
            adapter.execute(CASES[-1][0])
        except Unavailable as exc:
            expected = {"category": "RATE_LIMIT", "http_status": 429, "limit_kind": "unspecified"}
            if (any(exc.details.get(k) != v for k, v in expected.items())
                    or "private fixture error" in str(exc) + repr(exc.details)):
                raise SystemExit("Unexpected diagnosis of HTTP 429")
        else:
            raise SystemExit("HTTP 429 did not stop the model call")
        if server.requests != len(CASES):
            raise SystemExit("Unexpected requests before the tool-attempt fixture")
        for payload, proposal, tool, _ in server.attempts:
            value = adapter.execute(payload)
            if value.get("usage") != {"input_tokens": 26, "output_tokens": 10, "cached_input_tokens": 6}:
                raise SystemExit("Cumulative usage from two responses must be recorded once")
            if version == "0.180.0":
                if (value.get("codex_item") != "tool_attempt" or not value.get("protocol_error")
                        or "result" in value or tool in json.dumps(value)):
                    raise SystemExit("A reported tool attempt did not safely discard the proposal")
            elif value.get("result") != proposal:
                # 0.153.4 does not expose this attempt in exec JSONL.
                raise SystemExit("Legacy tool-attempt visibility changed")
    print(f"Loopback prompt bytes | default {server.original_size} | project {server.project_size}")
    if server.project_size >= server.original_size:
        raise SystemExit("Project role instructions did not reduce the direct CLI prompt")
    if server.requests != len(CASES) + 2 * len(server.attempts):
        raise SystemExit("Expected exactly two local responses per tool-attempt fixture")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", choices=SCHEMAS)
    version = parser.parse_args().version
    with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, isolated_environment(home), clear=True):
        os.environ["CODEX_HOME"] = home
        config = {"kind": "codex", "argv": ["codex"], "codex_home": home, "model": "", "timeout": 30}
        report = inspect_cli(config["argv"], "codex-cli " + version, SCHEMAS[version])
        print(json.dumps(report, indent=2))
        adapter = Reasoning(config)
        adapter.preflight()
        status = read_limits(config)["status"]
        if status != "login_required":
            raise SystemExit(f"Unexpected unauthenticated account/rateLimits/read status: {status}")
        with ThreadingHTTPServer(("127.0.0.1", 0), ResponsesFixture) as server:
            server.requests = 0
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                check_exec(adapter, server, version)
            finally:
                server.shutdown()
                worker.join()
        print(f"Codex {version} passed. App-server schema, permissions, login required, "
              "loopback legacy, scoped edits, final architect and tester exec, data probes, tool attempts, "
              "usage and HTTP 429. "
              "No hosted model or account used.")


if __name__ == "__main__":
    main()
