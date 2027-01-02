"""One bounded correction for a reported attempt, never replay a dispatch."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from agent_runtime.codex_events import completed_turn, enforce_item_policy
from agent_runtime.controller import Controller
from agent_runtime.io import Closed, Unavailable, canonical
from agent_runtime.prompts import PROJECT_PROFILE
from agent_runtime.reasoning import Reasoning
from agent_runtime.service import RunService
from runtime_support import proposal
import test_project_cli


ATTEMPT = {"type": "item.completed",
           "item": {"id": "item_0", "type": "tool_call", "tool": "PRIVATE_TOOL"}}
OPEN = dict(ATTEMPT, type="item.started")
MESSAGE = {"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "PRIVATE"}}
SEARCH = dict(OPEN, item=dict(OPEN["item"], tool="tool_search"))
ABORTED = (b"2027-01-02T11:30:36.327069Z ERROR codex_core::tools::router: error=Fatal error: "
           b"tool_search handler received unsupported payload\n"
           b"2027-01-02T11:30:36.327139Z ERROR codex_core::util: in-flight tool future failed during drain: "
           b"Fatal error: tool_search handler received unsupported payload\n")
EFFECT = {"type": "item.completed", "item": {"type": "command_execution", "command": "PRIVATE_COMMAND"}}
USAGE = {"input_tokens": 15, "output_tokens": 3, "cached_input_tokens": 9, "reasoning_output_tokens": 2}
END = {"type": "turn.completed", "usage": USAGE}
START = ({"type": "thread.started", "thread_id": "private"}, {"type": "turn.started"})


def process(*events, stderr=b"PRIVATE_STDERR"):
    stream = b"\n".join(event if isinstance(event, bytes) else canonical(event) for event in events)
    return subprocess.CompletedProcess([], 0, stream, stderr)


def rejected_search():
    result = process(*START, MESSAGE, SEARCH, END, stderr=ABORTED)
    return completed_turn(result, AssertionError, project=True, pinned=lambda: True)[2]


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
            ([OPEN, EFFECT, ATTEMPT], "command_execution"),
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
                self.assertEqual(stopped.exception.details["codex_item"], category)
                self.assertIs(stopped.exception.details["turn_completed"], True)
                self.assertNotIn("PRIVATE", repr(result) + str(stopped.exception))

    def test_aborted_lookup_requires_explicit_pinned_pre_dispatch_rejection(self):
        def observe(*events, stderr=ABORTED, project=True, pinned=True):
            result = process(*START, *events, stderr=stderr)
            return completed_turn(result, self.fail, project=project, pinned=lambda: pinned)[2]

        rejected = observe(MESSAGE, SEARCH, END)
        self.assertEqual(rejected, self.execute(ATTEMPT, END))
        final = dict(MESSAGE, item=dict(MESSAGE["item"], phase="final_answer"))
        self.assertEqual(observe(final, SEARCH, END), rejected)
        self.assertTrue(enforce_item_policy(rejected, {}, "test_design", project=True))
        self.assertNotIn("PRIVATE", repr(rejected))
        self.assertNotIn("tool_search", repr(rejected))
        for stderr in (b"", ABORTED.splitlines()[0], ABORTED.splitlines()[1], ABORTED + b"PRIVATE",
                       ABORTED.replace(b"unsupported", b"unexpected")):
            with self.subTest(stderr=stderr):
                self.assert_held(observe(MESSAGE, SEARCH, END, stderr=stderr))
        self.assert_held(observe(MESSAGE, SEARCH, END, pinned=False))
        self.assert_held(observe(MESSAGE, SEARCH, END, project=False))
        self.assert_held(observe(MESSAGE, SEARCH, dict(END, usage={"input_tokens": 1})))
        for item in ({"type": "agent_message", "text": "PRIVATE"},
                     dict(MESSAGE["item"], id=SEARCH["item"]["id"]),
                     dict(MESSAGE["item"], phase="PRIVATE"), dict(MESSAGE["item"], output="PRIVATE"),
                     dict(MESSAGE["item"], text=""), dict(MESSAGE["item"], id="a\nb")):
            self.assert_held(observe(dict(MESSAGE, item=item), SEARCH, END))
        for stream in ([SEARCH], [MESSAGE, OPEN], [MESSAGE, SEARCH, MESSAGE], [OPEN, ATTEMPT],
                       [MESSAGE, SEARCH, SEARCH], [ATTEMPT, MESSAGE, SEARCH], [MESSAGE, SEARCH, ATTEMPT],
                       [MESSAGE, dict(SEARCH, item=dict(SEARCH["item"], tool="apply_patch"))],
                       [MESSAGE, dict(SEARCH, item=dict(SEARCH["item"], output="PRIVATE"))],
                       [MESSAGE, dict(SEARCH, extra="PRIVATE")]):
            with self.subTest(stream=stream):
                self.assert_held(observe(*stream, END))
        self.assert_held(observe(MESSAGE, dict(SEARCH, type="item.updated"), END), "update")
        self.assert_held(observe(dict(ATTEMPT, item=dict(ATTEMPT["item"], result="PRIVATE")), END),
                         "unexpected_shape")

    def test_pinned_cli_probe_failure_preserves_completed_charge(self):
        peer = Reasoning({"kind": "codex", "argv": ["codex"], "codex_home": "/unused",
                          "model": "", "timeout": 30})
        for failure in (Unavailable("PRIVATE"), Closed("PRIVATE"), OSError("PRIVATE"),
                        subprocess.CompletedProcess([], 0, b"codex-cli 0.153.4", b"")):
            with patch("agent_runtime.reasoning.run", side_effect=[
                    process(*START, MESSAGE, SEARCH, END, stderr=ABORTED), failure]) as runner:
                result = peer.execute({"phase": "test_design", "retrieval": {"codex_profile": PROJECT_PROFILE}})
                self.assertEqual(runner.call_args.args[0], ["codex", "--version"])
                self.assertEqual(result["usage"]["input_tokens"], 15)
                self.assert_held(result)

    def assert_held(self, result, reason="unmatched_start"):
        with self.assertRaises(Closed) as stopped:
            enforce_item_policy(result, {}, "test_design", project=True)
        self.assertEqual(stopped.exception.details, dict(
            codex_item="unverified_tool_call", turn_completed=True, tool_event=reason))
        self.assertNotIn("PRIVATE", repr(result) + str(stopped.exception))
        self.assertNotIn("result", result)

    def test_unsettled_turn_is_never_an_autonomous_retry(self):
        for events in ((OPEN,), (OPEN, ATTEMPT), (ATTEMPT,), (ATTEMPT, *START, END),
                       (ATTEMPT, END, END), (END, EFFECT), (b'{"PRIVATE"', END), ([], END)):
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
            dict(result, usage={"input_tokens": True, "output_tokens": 1}),
            dict(result, protocol_detail={"codex_item": "tool_attempt", "turn_completed": 1}),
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

    def respond(self, argv, *, data=None, **kwargs):
        if argv == ["codex", "--version"]:
            return subprocess.CompletedProcess([], 0, b"codex-cli 0.180.0\n", b"")
        payload = json.loads(data)["input"]
        self.calls.append(payload)
        answer = proposal(payload)
        if payload["phase"] == "architect":
            answer.update(working_set=["app.py"], anchors=[dict(path="app.py", original="    return 1\n")])
        if payload["phase"] in {"architect", "test_design"} and "independent_checks" in payload["retrieval"]:
            answer.update(data_boundary="internal")
        message = b"PRIVATE_MUST_BE_IGNORED" if self.items else canonical(answer)
        Path(argv[argv.index("--output-last-message") + 1]).write_bytes(message)
        return process(*START, *self.items, END, stderr=ABORTED if SEARCH in self.items else b"")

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

    def design(self):
        self.items = []
        for phase in ("baseline", "architect", "test_design"):
            self.assertEqual(self.engine.tick()["phase"], phase)
        task = self.engine.task
        task["context_rounds"] = self.engine.policy["limits"]["context_rounds"] - 1
        self.engine.store.save()
        self.items = [MESSAGE, SEARCH]

    def test_last_design_turn_can_be_corrected_once_after_receipt_restart(self):
        self.design()

        def crash(_):
            raise KeyboardInterrupt

        self.engine.store.after_receipt = crash
        with self.assertRaises(KeyboardInterrupt):
            self.engine.tick()
        self.assertEqual(Controller.resume(self.root).tick()["status"], "RUNNING")
        self.assertEqual(len(self.calls), 3)
        self.assert_stopped(4, "repeated_tool_attempt", errors=2)
        first, corrected = self.calls[-2:]
        self.assertNotEqual(first["effect_id"], corrected["effect_id"])
        self.assertEqual(first["sources"], corrected["sources"])
        self.assertTrue(corrected["retrieval"]["final_correction"])
        for request in (first, corrected):
            self.assertIs(request["retrieval"]["final_test_turn"], True)
            self.assertEqual(request["retrieval"]["context_followups_remaining"], 0)

    def test_corrected_final_design_advances_without_reopening_lookups(self):
        self.design()
        self.assertEqual(self.engine.tick()["status"], "RUNNING")
        self.items = []
        status = Controller.resume(self.root).tick()
        self.assertEqual(status["phase"], "developer", status)
        self.assertEqual(self.calls[-1]["retrieval"]["context_followups_remaining"], 0)
        usage = self.service.usage()
        self.assertEqual((usage["recorded_calls"], usage["protocol_errors"], usage["unknown_outcomes"]), (4, 1, 0))
        self.assertEqual(usage["token_budget"]["charged"], 72)

    def test_final_correction_cannot_consume_reserved_delivery_calls(self):
        self.design()
        self.assertEqual(self.engine.tick()["status"], "RUNNING")
        self.items = []
        restored = Controller.resume(self.root)
        with patch.dict(restored.policy["limits"], model_calls=7):
            with self.assertRaises(Closed) as stopped:
                restored.model("test_design", restored.task)
        self.assertEqual(stopped.exception.code, "MODEL_BUDGET_EXHAUSTED")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.service.usage()["token_budget"]["charged"], 54)

    def test_ambiguous_final_design_turn_has_no_replacement(self):
        self.design()
        self.items = [OPEN]
        self.assert_stopped(3, "unverified_tool_call", errors=1)

    def assert_stopped(self, count, category, *, errors=None):
        for _ in range(2):
            result = Controller.resume(self.root).tick()
            self.assertEqual(result["status"], "BLOCKED_POLICY", result)
            self.assertEqual(result["diagnostic"]["code"], "CODEX_DATA_ONLY_VIOLATION")
            self.assertEqual(result["diagnostic"]["details"]["codex_item"], category)
            self.assertIsNone(result.get("pending_effect"))
        self.assertEqual(len(self.calls), count)
        usage = self.service.usage()
        self.assertEqual((usage["protocol_errors"], usage["unknown_outcomes"]),
                         (count if errors is None else errors, 0))
        self.assertEqual(usage["token_budget"]["charged"], count * 18)
        for path in [self.root / "state.json", *(self.root / "receipts").glob("*.json")]:
            self.assertNotIn(b"PRIVATE", path.read_bytes())
