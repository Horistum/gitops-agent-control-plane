"""Independent test authors need the same live sources even on their last turn."""
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
import unittest

from control_plane_core.schema import SchemaValidationError, validate_instance
from agent_runtime.contracts import ROLE_SCHEMAS, response_schema
from agent_runtime.controller import Controller
from agent_runtime.io import canonical
from agent_runtime.project_context import lookup_stalled
from agent_runtime.project_context_report import context_report
from agent_runtime.project_status import print_status
from agent_runtime.reasoning import Reasoning
from agent_runtime.store import Store
from agent_runtime.unittest_runner import command

import test_project_context as fixtures
from runtime_support import proposal


class TestContextDelivery(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.ProjectContextTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.config["reasoning"]["protocol"] = 2
        case.config["execution"]["commands"] = [
            command("tests", "junit.xml", ["test_base.py"], independent="tests/test_task_1.py")]
        case.config["test_paths"] = ["tests/test_task_1.py"]
        self.requests = []
        self.answers = {}

    def execute(self, payload):
        self.requests.append(payload)
        phase, task = payload["phase"], payload["task"]
        # The local fixture's developer protocol is scoped to one original line.
        view = {**payload, "task": dict(task, context=["app.py"])}
        if phase == "developer":
            row, = payload["retrieval"]["editable_regions"]
            output = proposal({**view, "phase": "reviewer"})
            output.update(acceptance_evidence=[], replacements=[
                dict(id=row["id"], delete_file=False, content="    return 2\n")])
        else:
            output = proposal(view)
        if phase == "architect":
            output["anchors"] = [dict(path="app.py", original="    return 1")]
        answer = self.answers.get((phase, task.get("context_rounds", 0)))
        if answer:
            output.update(verdict="need_context", **answer)
        if phase == "test_design":
            output["summary"] = "Designer's private notes"
        if phase == "tester" and output["verdict"] != "ready":
            output.update(edits=[], bindings=[])
        return {"result": output, "usage": {}}

    def start(self, **kw):
        self.case.start(**kw)
        self.engine = self.case.engine
        self.engine.reasoning = self

    def test_scoped_design_and_tester_retain_the_fixture_across_alternating_requests(self):
        self.answers = {
            ("test_design", 0): {"requested_files": ["tools/test.py"]},
            ("tester", 0): {"requested_files": ["README.md", "tools/test.py"]},
            ("tester", 1): {"requested_files": ["app.py", "tests/test_base.py"]},
        }
        self.start()
        status = self.case.stop()
        self.assertEqual(status["status"], "NEEDS_DECISION", status)
        design = [p for p in self.requests if p["phase"] == "test_design"]
        self.assertEqual(len(design), 2)
        for payload in design:
            self.assertIn("content", payload["sources"]["tests/test_base.py"])
            self.assertNotIn("app.py", payload["sources"])
            self.assertTrue(any(k.startswith("app.py#L") for k in payload["sources"]))
        tester = [p for p in self.requests if p["phase"] == "tester"]
        self.assertEqual(len(tester), 3)
        for payload in tester:
            self.assertIn("return 2", payload["sources"]["app.py"]["content"])
            self.assertIn("content", payload["sources"]["tools/test.py"])
            self.assertIn("content", payload["sources"]["tests/test_base.py"])
            self.assertNotIn(b"Designer's private notes", canonical(payload))
            self.assertNotIn("tests/test_task_1.py", payload["sources"])
        self.assertIn("content", tester[-1]["sources"]["README.md"])
        self.assertTrue(tester[-1]["retrieval"]["stalled"])
        self.assertTrue(tester[-1]["retrieval"]["final_test_turn"])
        self.assertEqual(tester[-1]["retrieval"]["context_followups_remaining"], 0)
        self.assertEqual(self.engine.task["independent_baseline"]["junit"]["assertion_failures"], 1)
        self.assertTrue(self.engine.task["candidate_evidence"]["passed"])

    def test_search_without_hits_keeps_code_and_fixtures_and_never_grants_test_authority(self):
        self.answers = {("tester", i): {"requested_searches": ["no-such-symbol-" + str(i)]}
                        for i in range(3)}
        self.start()
        status = self.case.stop()
        self.assertEqual(status["diagnostic"]["code"], "CONTEXT_LIMIT", status)
        last = self.requests[-1]
        self.assertTrue(last["retrieval"]["final_test_turn"])
        for path in ("app.py", "tests/test_base.py"):
            self.assertIn("content", last["sources"][path])
        self.assertNotIn("proposal", self.engine.task)
        self.assertEqual(len(context_report(self.engine.store, role="tester")["calls"]), 3)
        self.assertIsNone(self.engine.state["pending"])

    def test_final_blocker_is_not_a_test_failure_and_survives_receipt_replay(self):
        self.start(calls=7, tokens=320000)
        for _ in range(16):
            if (self.engine.task or {}).get("phase") == "tester":
                break
            result = self.engine.tick()
            self.assertEqual(result["status"], "RUNNING", result)
        else:
            self.fail("Never reached the independent tester")

        def blocked(payload):
            response = self.execute(payload)
            response["result"].update(verdict="blocked", edits=[], bindings=[],
                                       summary="AC-1 requires a missing public fixture.")
            return response

        class Crash(BaseException):
            pass

        def crash(_):
            raise Crash()

        self.engine.reasoning = SimpleNamespace(execute=blocked)
        self.engine.store.after_receipt = crash
        with self.assertRaises(Crash):
            self.engine.tick()
        pending = Store(self.engine.root).state["pending"]
        self.assertTrue(pending["request"]["payload"]["retrieval"]["final_test_turn"])
        count = len(self.requests)
        status = Controller(self.engine.root, reasoning=self).tick()
        self.assertEqual(len(self.requests), count)
        self.assertEqual(status["status"], "FAILED", status)
        self.assertEqual(status["diagnostic"]["code"], "TEST_PROPOSAL_BLOCKED")
        self.assertIn("AC-1", status["reason"])
        self.assertNotIn("proposal", Store(self.engine.root).state["task"])
        with redirect_stdout(StringIO()) as out:
            print_status(self.engine.root)
        self.assertIn("agentctl context --role tester", out.getvalue())

    def test_final_schema_is_local_and_rejects_context_with_any_verdict(self):
        for role in ("test_design", "tester"):
            fields = response_schema(dict(phase=role, retrieval={"final_test_turn": True}))["properties"]
            self.assertEqual(fields["verdict"]["enum"], ["ready", "blocked"])
            for name in ("requested_files", "requested_searches", "requested_facts"):
                with self.assertRaises(SchemaValidationError):
                    validate_instance(["again"], fields[name])
                validate_instance([], fields[name])
            self.assertIn("need_context", ROLE_SCHEMAS[role]["properties"]["verdict"]["enum"])

    def test_completed_worker_response_reuses_the_final_schema_on_recovery(self):
        requests = []

        def execute(payload, schema, instructions, *, recover_only=False):
            requests.append((schema, instructions, recover_only))
            return {"result": dict(verdict="blocked", risk="low", summary="Missing AC-1 fixture",
                                   requested_files=[], edits=[], bindings=[], findings=[], acceptance_evidence=[])}

        runner = Reasoning({"worker": {}})
        runner.worker = SimpleNamespace(execute=execute)
        payload = dict(phase="tester", retrieval={"final_test_turn": True})
        value = runner.execute(payload)
        self.assertIn("result", value)
        self.assertEqual(value, runner.recover_completed(payload))
        sent, recovered = requests
        self.assertEqual(sent[:2], recovered[:2])
        self.assertEqual(sent[0], response_schema(payload))
        self.assertFalse(sent[2])
        self.assertTrue(recovered[2])

    def test_secondary_search_hits_cannot_keep_reopening_the_same_sources(self):
        event = {"kind": "need_context", "searches": 1}
        task = {"context_activity": [event], "requested_files": ["app.py"],
                "search_results": {"term": {"matches": [{"path": "app.py"}, {"path": "another.py"}]}}}
        previous = {"sources": {"app.py": {"observed_sha256": "hash"}}}
        sources = {"app.py": {"content": "source", "sha256": "hash"}}
        self.assertFalse(lookup_stalled(task, previous, sources))
        task["context_activity"].append(event)
        self.assertTrue(lookup_stalled(task, previous, sources))
        sources["another.py"] = {"content": "new", "sha256": "other"}
        self.assertFalse(lookup_stalled(task, previous, sources))

    def test_ranges_are_progress_only_when_they_add_content(self):
        path = "fixture.py"
        task = {"context_activity": [{"kind": "need_context"}], "requested_files": [path]}
        previous = {"sources": {path: {"observed_sha256": "hash"}}}
        row = dict(content="source", sha256="hash", excerpt={"start": 2, "end": 4})
        self.assertTrue(lookup_stalled(task, previous, {path: dict(content="source", sha256="hash")}))
        task["requested_files"] = ["fixture.py#L2-L4"]
        self.assertTrue(lookup_stalled(task, previous, {"fixture.py#L2-L4": row}))
        previous = {"sources": {"fixture.py#L1-L5": {"sha256": "hash", "observed_sha256": "slice",
                                                    "excerpt": {"start": 1, "end": 5}}}}
        self.assertTrue(lookup_stalled(task, previous, {"fixture.py#L2-L4": row}))
        self.assertFalse(lookup_stalled(task, previous, {path: dict(content="source", sha256="hash")}))
        self.assertFalse(lookup_stalled(task, previous, {"fixture.py#L2-L4": dict(row, sha256="new")}))
