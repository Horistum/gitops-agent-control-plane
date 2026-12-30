"""One bounded correction for a reported attempt, never replay a dispatch."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from agent_runtime.codex_events import enforce_item_policy
from agent_runtime.controller import Controller
from agent_runtime.io import Closed, canonical
from agent_runtime.prompts import PROJECT_PROFILE
from agent_runtime.reasoning import Reasoning
from agent_runtime.service import RunService
from runtime_support import proposal
import test_project_cli


ATTEMPT = {"type": "item.completed",
           "item": {"id": "item_0", "type": "tool_call", "tool": "PRIVATE_TOOL"}}
EFFECT = {"type": "item.completed", "item": {"type": "command_execution", "command": "PRIVATE_COMMAND"}}
USAGE = {"input_tokens": 15, "output_tokens": 3, "cached_input_tokens": 9, "reasoning_output_tokens": 2}
END = {"type": "turn.completed", "usage": USAGE}
START = ({"type": "thread.started", "thread_id": "private"}, {"type": "turn.started"})


def process(*events):
    stream = b"\n".join(event if isinstance(event, bytes) else canonical(event) for event in events)
    return subprocess.CompletedProcess([], 0, stream, b"PRIVATE_STDERR")


class CodexEventTests(unittest.TestCase):
    def execute(self, *events, project=True):
        provider = Reasoning({"kind": "codex", "argv": ["codex"], "codex_home": "/unused",
                              "model": "", "timeout": 30})
        profile = {"codex_profile": PROJECT_PROFILE} if project else {}
        with patch("agent_runtime.reasoning.run", return_value=process(*START, *events)), \
                patch("agent_runtime.reasoning.read_json", side_effect=AssertionError("discard the entire proposal")):
            return provider.execute({"phase": "discovery", "retrieval": profile})

    def test_completed_effects_and_ambiguous_items_preserve_usage_and_stop(self):
        for events, category in (
            ([EFFECT], "command_execution"),
            ([ATTEMPT, EFFECT], "command_execution"),
            ([ATTEMPT, ATTEMPT], "multiple_tool_attempts"),
            ([dict(ATTEMPT, type="item.started")], "unverified_tool_call"),
            ([dict(ATTEMPT, item=dict(ATTEMPT["item"], result="PRIVATE"))], "unverified_tool_call"),
            ([dict(ATTEMPT, item={"type": "PRIVATE_ITEM"})], "unknown_item"),
            ([dict(ATTEMPT, item=[])], "malformed_item"),
            ([{"type": "PRIVATE_EVENT"}], "unknown_event"),
        ):
            with self.subTest(category=category):
                result = self.execute(*events, END)
                self.assertEqual(result["usage"], {"input_tokens": 15, "cached_input_tokens": 9, "output_tokens": 3})
                self.assertEqual(result["provider"]["codex_usage_details"], {"reasoning_output_tokens": 2})
                self.assertNotIn("result", result)
                with self.assertRaises(Closed) as stopped:
                    enforce_item_policy(result, {}, "discovery", project=True)
                self.assertEqual(stopped.exception.code, "CODEX_DATA_ONLY_VIOLATION")
                self.assertEqual(stopped.exception.details, {"codex_item": category, "turn_completed": True})
                self.assertNotIn("PRIVATE", repr(result) + str(stopped.exception))

    def test_unsettled_turn_is_never_an_autonomous_retry(self):
        for events in ((ATTEMPT,), (ATTEMPT, *START, END), (ATTEMPT, END, END), (END, EFFECT), (b'{"PRIVATE"', END), ([], END)):
            with self.subTest(events=events), self.assertRaises(Closed) as stopped:
                self.execute(*events)
            self.assertFalse(stopped.exception.details["turn_completed"])
            self.assertNotIn("PRIVATE", str(stopped.exception) + repr(stopped.exception.details))

    def test_only_project_role_with_complete_accounting_can_correct_once(self):
        result = self.execute(ATTEMPT, END)
        enforce_item_policy(result, {}, "discovery", project=True)
        for proposal_result in (
            self.execute(ATTEMPT, END, project=False),
            self.execute(ATTEMPT, dict(END, usage={})),
            self.execute(ATTEMPT, dict(END, usage={"input_tokens": 5})),
            self.execute(ATTEMPT, dict(END, usage={"input_tokens": True})),
            dict(result, result={"verdict": "ready"}),
            dict(result, protocol_detail={}),
            dict(result, codex_item="PRIVATE"),
        ):
            with self.subTest(result=proposal_result), self.assertRaises(Closed) as stopped:
                enforce_item_policy(proposal_result, {}, "discovery", project=True)
            self.assertNotIn("PRIVATE", str(stopped.exception))
        with self.assertRaises(Closed):
            enforce_item_policy(result, {}, "discovery", project=False)

    def test_portable_command_cannot_author_codex_receipt_markers(self):
        peer = Reasoning({"kind": "command", "protocol": 2, "model": "fixture",
                          "argv": ["fixture"], "timeout": 1})
        payload = {"phase": "discovery", "task": {}, "eligible_items": ["TASK-1"]}
        response = dict(schema="command-reasoning/v2", result=proposal(payload), usage={},
                        provider=dict(id="fixture", model="fixture", request_id=""), codex_item="tool_attempt")
        with patch("agent_runtime.reasoning.run", return_value=process(response)):
            result = peer.execute(payload)
        self.assertIn("protocol_error", result)
        self.assertNotIn("codex_item", result)
        self.assertNotIn("result", result)

    def test_invalid_last_message_does_not_lose_completion_or_disclose_text(self):
        def corrupt(argv, **kwargs):
            Path(argv[argv.index("--output-last-message") + 1]).write_bytes(b"PRIVATE_BAD_JSON")
            return process(*START, END)

        with patch("agent_runtime.reasoning.run", side_effect=corrupt):
            result = Reasoning({"kind": "codex", "argv": ["codex"], "codex_home": "/unused",
                                "model": "", "timeout": 30}).execute({"phase": "tester"})
        self.assertIn("protocol_error", result)
        self.assertEqual(result["usage"]["input_tokens"], 15)
        self.assertNotIn("PRIVATE", repr(result))


@unittest.skipUnless(shutil.which("git"), "Local project requires git")
class ProjectCodexEventTests(unittest.TestCase):
    def setUp(self):
        fixture = test_project_cli.ProjectTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.isolated_test_peer()
        home, binary = fixture.root / "codex", fixture.root / "bin"
        home.mkdir(mode=0o700)
        binary.mkdir()
        (binary / "codex").symlink_to(sys.executable)
        self.enterContext(patch.dict(os.environ, PATH=str(binary) + os.pathsep + os.environ["PATH"]))
        fixture.invoke("init", "--allow", "app.py", "--image", test_project_cli.IMAGE,
                       "--codex-home", str(home), "--tokens", "320000")
        _, head, config, goal, _ = fixture.project.inputs("Return two")
        with patch.object(Reasoning, "preflight"):
            self.engine = fixture.project.start(config, goal, head)
        self.root = self.engine.root
        self.service = RunService(self.root)
        self.calls = []
        self.items = [ATTEMPT]
        self.enterContext(patch("agent_runtime.reasoning.run", side_effect=self.respond))

    def respond(self, argv, *, data, **kwargs):
        payload = json.loads(data)["input"]
        self.calls.append(payload)
        answer = proposal(payload)
        if payload["phase"] == "architect":
            answer.update(working_set=["app.py"], anchors=[dict(path="app.py", original="    return 1\n")])
            if "independent_checks" in payload["retrieval"]:
                answer.update(data_boundary="internal")
        message = b"PRIVATE_MUST_BE_IGNORED" if self.items else canonical(answer)
        Path(argv[argv.index("--output-last-message") + 1]).write_bytes(message)
        return process(*START, *self.items, END)

    def test_receipt_recovery_then_independently_charged_corrected_turn(self):
        def crash(_):
            raise KeyboardInterrupt

        self.engine.store.after_receipt = crash
        with self.assertRaises(KeyboardInterrupt):
            self.engine.tick()
        self.assertEqual(Controller.resume(self.root).tick()["status"], "RUNNING")
        self.assertEqual(len(self.calls), 1)
        usage = self.service.usage()
        self.assertEqual((usage["recorded_calls"], usage["protocol_errors"], usage["unknown_outcomes"]), (1, 1, 0))
        self.assertEqual(usage["token_budget"]["charged"], 18)
        self.items = []
        self.assertEqual(Controller.resume(self.root).tick()["phase"], "baseline")
        first, corrected = self.calls
        self.assertNotEqual(first["effect_id"], corrected["effect_id"])
        self.assertEqual(corrected["task"]["context_rounds"], 1)
        self.assertIn("tool attempt", corrected["task"]["feedback"][-1]["detail"])
        self.assertNotIn("PRIVATE", repr(corrected))
        usage = self.service.usage()
        self.assertEqual((usage["reserved_calls"], usage["protocol_errors"], usage["unknown_outcomes"]), (2, 1, 0))
        self.assertEqual(usage["token_budget"]["charged"], 36)

    def test_architect_corrects_without_restarting_discovery_or_reissuing_prior_effect(self):
        self.items = []
        self.assertEqual(self.engine.tick()["phase"], "baseline")
        self.assertEqual(self.engine.tick()["phase"], "architect")
        self.items = [ATTEMPT]
        status = self.engine.tick()
        self.assertEqual((status["status"], status["phase"]), ("RUNNING", "architect"))
        self.items = []
        status = Controller.resume(self.root).tick()
        self.assertIn(status["phase"], ("test_design", "developer"), status)
        self.assertEqual([p["phase"] for p in self.calls], ["discovery", "architect", "architect"])
        _, original, corrected = self.calls
        self.assertNotEqual(original["effect_id"], corrected["effect_id"])
        self.assertEqual(original["sources"], corrected["sources"])
        self.assertEqual(corrected["task"]["context_rounds"], 1)
        self.assertIn("tool attempt", corrected["task"]["feedback"][-1]["detail"])
        self.assertEqual(self.service.usage()["token_budget"]["charged"], 54)

    def test_repeated_attempt_stops_across_resume(self):
        self.assertEqual(self.engine.tick()["status"], "RUNNING")
        self.assert_stopped(2, "repeated_tool_attempt")

    def test_observed_effect_stops_at_once(self):
        self.items = [EFFECT]
        self.assert_stopped(1, "command_execution")

    def assert_stopped(self, count, category):
        for _ in range(2):
            result = Controller.resume(self.root).tick()
            self.assertEqual(result["status"], "BLOCKED_POLICY", result)
            self.assertEqual(result["diagnostic"]["code"], "CODEX_DATA_ONLY_VIOLATION")
            self.assertEqual(result["diagnostic"]["details"]["codex_item"], category)
            self.assertIsNone(result.get("pending_effect"))
        self.assertEqual(len(self.calls), count)
        usage = self.service.usage()
        self.assertEqual((usage["protocol_errors"], usage["unknown_outcomes"]), (count, 0))
        self.assertEqual(usage["token_budget"]["charged"], count * 18)
        for path in [self.root / "state.json", *(self.root / "receipts").glob("*.json")]:
            self.assertNotIn(b"PRIVATE", path.read_bytes())
