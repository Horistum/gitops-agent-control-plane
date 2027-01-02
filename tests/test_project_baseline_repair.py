"""The first negative-control correction cannot consume later proof or production work."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from agent_runtime import project_repairs, project_test_correction as correction
from agent_runtime.context import role_view, summarize_mismatch
from agent_runtime.controller import Controller
from agent_runtime.io import Closed, canonical
from agent_runtime.reasoning import provider_request
from agent_runtime.store import Store
import test_project_evidence as fixtures


def baseline_reply(payload, result):
    """Make one incorrectly green behavior case, then fix only that assertion."""
    wrong, right = "self.assertEqual(value(), 1)", "self.assertEqual(value(), 2)"
    if payload["phase"] != "tester" or "supplement" in payload["retrieval"]["independent_checks"]:
        return
    if "test_correction" in payload["retrieval"]:
        result.pop("edits")
        result["corrections"] = [dict(original=wrong, replacement=right)]
    else:
        edit, = result["edits"]
        edit["content"] = edit["content"].replace(right, wrong)


class BaselineRepair(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = fixtures.IsolatedChecks()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.turns = []
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.answer))

    def answer(self, payload):
        response = self.fixture.answer(payload)
        if payload["phase"] == "tester":
            baseline_reply(payload, response["result"])
            self.turns.append((deepcopy(payload), deepcopy(response["result"])))
        return response

    def rejected(self):
        project = self.fixture.trial.project
        _, head, policy, goal, _ = project.inputs("Return two by default. Reject reserved 33 and 34.")
        engine = project.start(policy, goal, head)
        for _ in range(20):
            engine = Controller(engine.root)
            state = engine.tick()
            self.assertEqual(state["status"], "RUNNING", state.get("reason"))
            if engine.task and engine.task.get("baseline_repairs"):
                return Controller(engine.root)
        self.fail("Did not reach the initial correction")

    def test_correct_one_assertion_replay_receipt_and_then_extend_coverage(self):
        engine = self.rejected()
        original = engine.task["head"]
        self.assertIsNone(engine.task["frozen_tests"])
        self.assertFalse(project_repairs.repaired(engine.task))
        self.assertEqual(engine.task["phase"], "tester")
        reason, = engine.task["feedback"]
        self.assertEqual(reason["repair_counter"], "baseline_repairs")
        self.assertEqual(reason["test_mismatch"]["expected_assertions_missing"]["total"], 1)
        self.assertEqual(project_repairs.remaining(engine.policy, engine.task, "tester"), 2)
        for phase in ("reviewer", "developer", "chief_plan", "tester"):
            self.assertNotIn("test_correction", role_view(engine.task, phase))

        def crash(_):
            raise KeyboardInterrupt

        engine.store.after_receipt = crash
        with self.assertRaises(KeyboardInterrupt):
            engine.tick()
        pending = Store(engine.root).state["pending"]
        self.assertEqual(pending["kind"], "model")
        first, second = self.turns
        payload, proposed = second
        wire = provider_request(payload)
        self.assertIn("corrections", wire["output_schema"]["required"])
        self.assertNotIn("edits", wire["output_schema"]["properties"])
        self.assertIn("original substrings", wire["instructions"])
        self.assertNotIn("complete replacement", wire["instructions"])
        self.assertLess(len(canonical(proposed)), len(canonical(first[1])))
        draft = payload["retrieval"]["test_correction"]
        self.assertEqual(draft["source"], first[1]["edits"][0]["content"])
        self.assertNotIn("AgentctlNegativeControls", draft["source"])
        self.assertNotIn("tests/test_base.py", payload["sources"])
        self.assertIn("app.py", payload["sources"])
        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=AssertionError("redispatched")):
            replay = Controller(engine.root)
            after = replay.tick()
        self.assertEqual(after["phase"], "apply_tester")
        self.assertEqual(replay.task["head"], original)
        self.assertNotIn("test_correction", replay.task)
        self.assertIn("NEEDS_DECISION", self.fixture.invoke("resume", expected=2))
        state = self.fixture.trial.state()
        task = state["task"]
        self.assertEqual((task["baseline_repairs"], task["repairs"], task["test_repairs"]), (1, 0, 1))
        self.assertEqual(len(task["frozen_tests"]["edits"]), 2)
        self.assertIn("self.assertEqual(value(), 2)", task["frozen_tests"]["edits"][0]["content"])
        self.assertTrue(task["candidate_evidence"]["passed"])
        self.assertEqual(len(self.turns), 3)
        self.assertNotIn("test_correction", self.turns[-1][0]["retrieval"])
        self.assertEqual(state["model_calls"], len(self.fixture.trial.observed))
        self.assertFalse(task.get("merge_sha"))

    def test_no_inconsistent_patch_or_transfer_to_a_different_authority(self):
        engine = self.rejected()
        task = engine.task
        draft = task["test_correction"]["draft"]
        output = dict(bindings=draft["bindings"], probes=draft["probes"], corrections=[])
        call = lambda **edits: correction.apply(engine.policy, task, dict(output, **edits))
        change = [dict(original="value(), 1", replacement="value(), 2")]
        overlaps = [*change, dict(original="self.assertEqual(value(), 1)", replacement="other()")]
        invalid_probes = deepcopy(draft["probes"])
        invalid_probes[0].update(base_failures=[])
        for overrides in ({}, dict(bindings=[]), dict(probes=[]), dict(edits=[]),
                          dict(probes=invalid_probes),
                          dict(bindings=[dict(draft["bindings"][0], test_id="other.name:test_rebound")]),
                          dict(corrections=[dict(original="value", replacement="f")]),
                          dict(corrections=[dict(original="absent", replacement="a")]),
                          dict(corrections=[dict(original="value(), 1", replacement="value(), 1")]),
                          dict(corrections=overlaps),
                          dict(corrections=[*change, dict(original="value(), 2", replacement="value(), 3")])):
            with self.subTest(overrides=overrides), self.assertRaises(Closed):
                call(**overrides)
        for stale in (dict(head="x"), dict(base="x"), dict(spec_hash="x"), dict(attempt=2),
                      dict(frozen_tests={}), dict(supplement={"x": 1}), dict(phase="developer"),
                      dict(baseline_repairs=0)):
            with self.subTest(stale=stale), patch.dict(task, stale), self.assertRaises(Closed):
                call(corrections=change)
        with patch.dict(draft, source="other"), self.assertRaises(Closed):
            call(corrections=change)
        with patch.dict(engine.policy, test_paths=["other.py"]), self.assertRaises(Closed):
            call(corrections=change)
        edit, = call(corrections=change)["edits"]
        self.assertEqual(edit["content"], draft["source"].replace("value(), 1", "value(), 2"))
        self.assertEqual(edit["path"], engine.policy["test_paths"][0])

    def test_correct_missing_binding_without_resending_any_source(self):
        requests = []

        def incorrect_id(payload):
            response = self.fixture.answer(payload)
            if payload["phase"] == "tester" and "supplement" not in payload["retrieval"]["independent_checks"]:
                requests.append(payload)
                result = response["result"]
                if len(requests) == 1:
                    result["bindings"][0]["test_id"] += "_absent"
                else:
                    result.pop("edits")
                    result["corrections"] = []
            return response

        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=incorrect_id):
            engine = self.rejected()
            original = engine.task["test_correction"]["draft"]
            state = engine.tick()
        self.assertEqual(state["phase"], "apply_tester")
        self.assertEqual(len(requests), 2)
        proposal = engine.task["proposal"]
        self.assertTrue(proposal["edits"][0]["content"].startswith(original["source"]))
        self.assertEqual(proposal["bindings"][0]["test_id"] + "_absent", original["bindings"][0]["test_id"])
        self.assertNotIn("test_repairs", engine.task)

    def test_preserve_requested_and_imported_examples_or_fall_back_to_full_proposal(self):
        engine = self.rejected()
        task = engine.task
        draft = task["test_correction"]["draft"]
        payload = dict(retrieval={"inventory": {"paths": []}},
                       sources={key: dict(content="data") for key in
                                ("tests/test_other.py", "tests/test_kept.py", "tests/test_value.py", "app.py")})
        untouched = deepcopy(payload)
        policy = dict(engine.policy, limits=dict(engine.policy["limits"], context_bytes=128))
        correction.prepare(policy, task, payload)
        self.assertEqual(payload, untouched)
        task["requested_files"] = ["tests/test_kept.py#L1-L40"]
        self.assertIn("test_value", draft["source"])
        correction.prepare(engine.policy, task, payload)
        self.assertNotIn("inventory", payload["retrieval"])
        self.assertEqual(payload["retrieval"]["test_correction"], draft)
        self.assertCountEqual(payload["sources"], ("tests/test_kept.py", "tests/test_value.py", "app.py"))

    def test_allowance_is_once_and_only_for_new_policies_before_freeze(self):
        policy = dict(project_workflow=dict(autonomous_repair="v1", evidence_review="v1"), limits=dict(repairs=1))
        for override in (dict(frozen_tests={}), dict(supplement={"reason": "coverage"}), dict(baseline_repairs=1)):
            self.assertFalse(project_repairs.baseline_available(policy, override))
        self.assertFalse(project_repairs.baseline_available(dict(policy, limits=dict(repairs=0)), {}))
        old = dict(policy, project_workflow=dict(evidence_review="v1"))
        self.assertEqual(project_repairs.charge(old, {}, "tester", initial=True), "test_repairs")
        task = {}
        self.assertEqual(project_repairs.charge(policy, task, "tester", initial=True), "baseline_repairs")
        self.assertEqual(project_repairs.charge(policy, task, "tester", initial=True), "test_repairs")
        with self.assertRaises(Closed):
            project_repairs.charge(policy, task, "tester", initial=True)
        self.assertEqual(project_repairs.charge(policy, task, "developer", initial=True), "repairs")

    def test_expected_assertion_traces_do_not_hide_the_failure_under_repair(self):
        expected = [f"a_{index}" for index in range(12)]
        details = {name: "expected" * 100 for name in expected}
        details.update(z_error="unexpected exception", z_failure="unexpected regression")
        junit = dict(failed_identities=expected + ["z_failure"], error_identities=["z_error"], details=details)
        mismatch = summarize_mismatch(dict(unexpected_failures=["z_failure"]))
        row = dict(phase="independent_baseline", kind="baseline_mismatch", repair_counter="baseline_repairs",
                   test_mismatch=mismatch, observation=dict(junit=junit))
        task = dict(test_correction={"draft": "private"}, feedback=[row] + [dict(phase="tester")] * 3)
        seen = role_view(task, "tester")["feedback"][0]["observation"]["junit"]
        self.assertEqual(seen["failed_identities"], dict(total=13, omitted=12, sample=["z_failure"]))
        self.assertEqual(seen["details"]["omitted"], 12)
        self.assertEqual([r["id"] for r in seen["details"]["sample"]], ["z_error", "z_failure"])
        self.assertEqual(len(details), 14)
