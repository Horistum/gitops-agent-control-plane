"""Operator costs from saved requests and receipts. No provider or online account access."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import unittest
from unittest.mock import patch

from agent_runtime.context import role_view
from agent_runtime.io import Closed, NotDispatched
from agent_runtime.project_cli import main
from agent_runtime.project_forecast import remaining_roles, replan_quote
from agent_runtime.project_repair_report import allowances
from agent_runtime.usage import usage_report
import test_project_context_report as reports
import test_project_evidence as fixtures


class PolicyHoldTests(unittest.TestCase):
    def setUp(self):
        trial = fixtures.IsolatedChecks()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        self.invoke = trial.invoke
        project = trial.trial.project
        _, head, config, goal, _ = project.inputs("Return two")
        config["limits"]["tokens"]["total"] = 450000
        engine = self.engine = project.start(config, goal, head)
        self.assertEqual(engine.tick()["phase"], "baseline")
        engine.task.update(phase="architect_accept", frozen_tests={"edits": []}, test_repairs=2)

    def hold(self):
        exc = Closed("Independent test repair budget exhausted")
        self.engine.hold(str(exc), kind="BLOCKED_POLICY", exc=exc)
        self.engine.store.save()

    def test_six_call_fresh_attempt_cannot_be_replaced_by_one_more_acceptance(self):
        engine = self.engine
        store = engine.store
        for turn in range(1, 16):
            engine.task["turn"] = turn
            amount = 25000 if turn < 15 else 414670 - store.token_budget.report()["charged"]
            payload = dict(phase="architect_accept", task=role_view(engine.task, "architect_accept"))
            store.effect("model", payload, lambda _: dict(usage=dict(input_tokens=4000, output_tokens=amount-4000)))
        self.hold()
        before = store.path.read_bytes(), store.token_budget.path.read_bytes()
        with patch("subprocess.Popen", side_effect=AssertionError), patch("socket.socket", side_effect=AssertionError), \
                patch("agent_runtime.project_history_cost.print_sample", side_effect=AssertionError):
            budget = self.invoke("budget")
            status = self.invoke("status")
        for text in (status, budget):
            self.assertIn("414670 / 450000", text)
            self.assertRegex(text, r"Test repairs +2 / 2 \(exhausted\)")
            self.assertRegex(text, r"Production repairs +0 / 2")
            self.assertIn("minimum calls 6 | available 4", text)
            self.assertIn("insufficient calls", text)
            self.assertIn("short at base", text)
            self.assertIn("Only agentctl cancel remains", text)
            self.assertNotIn("agentctl replan", text)
            self.assertNotIn("budget --tokens", text)
            self.assertNotIn("one pass", text)
            self.assertNotIn("Recovery target", text)
        self.assertIn("Model calls 16 / 20", budget)
        self.assertIn("POLICY_BLOCKED", status)
        self.assertEqual(before, (store.path.read_bytes(), store.token_budget.path.read_bytes()))

    def test_fresh_attempt_affordability_is_separate_from_policy_and_replan_authority(self):
        self.hold()
        status = self.invoke("status")
        self.assertIn("fits at base", status)
        self.assertIn("agentctl replan", status)
        self.assertNotIn("Only agentctl cancel", status)
        state = self.engine.state
        budget = self.engine.store.token_budget.report()
        before = deepcopy(state)
        shortage = replan_quote(state, dict(budget, remaining=0))
        self.assertFalse(shortage.fits)
        self.assertTrue(shortage.tokens_only)
        self.assertEqual(state, before)
        state["policy"]["limits"]["tokens"]["limits"]["developer"] = 1
        budget["by_role"]["developer"] = {"remaining": 1}
        limited = replan_quote(state, budget)
        self.assertIn("insufficient role allowance for developer", limited.summary)
        self.assertFalse(limited.fits or limited.tokens_only)
        state["owner_replans"] = {self.engine.task["id"]: 2}
        unavailable = replan_quote(state, budget)
        self.assertIn("replan unavailable", unavailable.summary)
        self.assertFalse(unavailable.fits or unavailable.tokens_only)

    def test_exchanged_repair_is_counted_once_in_the_effective_limits(self):
        policy = deepcopy(self.engine.policy)
        policy["project_workflow"]["coordinated_review"] = "v1"
        task = dict(self.engine.task, proof_reserve_used=True, test_repairs=3)
        rows = dict(allowances(policy, task))
        self.assertEqual(rows["Production repairs"], "0 / 1")
        self.assertEqual(rows["Test repairs"], "3 / 3 (exhausted)")
        self.assertIn("Proof reserve", rows)
        task.update(phase="tester", supplement={"criteria": ["AC-1"]})
        state = dict(self.engine.state, task=task, policy=policy)
        self.assertEqual(remaining_roles(state), ["tester", "reviewer", "architect_accept"])


class RepairUsageTests(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = reports.ContextReportTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.call = fixture.call
        self.store = fixture.store
        self.state = self.store.state
        self.state["policy"].update(project_workflow={"evidence_review": "v1"}, reasoning={"kind": "codex"})
        self.task = self.state["task"]
        self.task.update(repairs=0)

    def invoke(self, *args, expected=0):
        before = self.fixture.snapshot()
        with patch("subprocess.Popen", side_effect=AssertionError), patch("socket.socket", side_effect=AssertionError), \
                redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = main(["usage", "--product", str(self.fixture.product), "--repairs", *args])
        text = out.getvalue() + err.getvalue()
        self.assertEqual(code, expected, text)
        self.assertNotIn("PRIVATE", text)
        self.assertEqual(before, self.fixture.snapshot())
        return text

    def test_costs_cover_each_role_once_across_repairs_and_attempts(self):
        self.call({"PRIVATE": {"content": "PRIVATE"}}, usage={"input_tokens": 0, "output_tokens": 3})
        self.task["baseline_repairs"] = 1
        self.call({}, turn=1, usage={"input_tokens": 12, "output_tokens": 4, "cached_input_tokens": 10})
        self.call({}, turn=2, role="reviewer", usage={"input_tokens": 8, "output_tokens": 2})
        self.task["test_repairs"] = 1
        self.call({}, turn=3, usage={"input_tokens": 25, "output_tokens": 6})
        self.call({}, turn=4, usage={"input_tokens": 0}, error=True)
        self.call({}, turn=5, role="architect_accept", usage={"input_tokens": 30, "output_tokens": 1})
        self.task.update(repairs=1)
        self.call({}, turn=6, role="developer", usage={"input_tokens": 8, "output_tokens": 7,
                                                      "reasoning_output_tokens": 3})
        self.task.update(test_repairs=2)
        self.call({}, turn=7, usage={})
        self.task.update(test_repairs=3, proof_reserve_used=True)
        self.call({}, turn=8, usage={"input_tokens": 14, "output_tokens": 2})
        self.task.update(attempt=2, test_repairs=0, baseline_repairs=0, repairs=0, proof_reserve_used=False)
        self.state["effect_epoch"] += 1
        self.call({}, role="architect", usage={"input_tokens": 0, "output_tokens": 0})
        self.state.update(task=None)
        self.store.save()
        report = json.loads(self.invoke("--json", "--run-id", self.fixture.key))
        self.assertFalse(report["billing_ready"])
        self.assertEqual([(p["attempt"], p["repair_type"], p["repair_number"]) for p in report["periods"]],
                         [(1, "initial", None), (1, "initial_test", 1), (1, "test", 1), (1, "production", 1),
                          (1, "test", 2), (1, "test_reserve", 3), (2, "initial", None)])
        self.assertEqual(report["by_type"]["initial_test"]["reported_tokens"], 26)
        correction = report["periods"][2]
        self.assertEqual(correction["by_role"]["tester"]["reported_tokens"], 31)
        self.assertTrue(correction["by_role"]["tester"]["partial"])
        self.assertEqual(correction["totals"]["reported_tokens"], 62)
        self.assertIsNone(report["periods"][4]["totals"]["reported_tokens"])
        self.assertEqual(report["periods"][-1]["totals"]["reported_tokens"], 0)
        original = usage_report(self.store)
        self.assertEqual(report["totals"]["reserved_calls"], original["reserved_calls"])
        self.assertEqual(report["totals"]["reported_tokens"], 122)
        self.assertEqual(report["totals"]["cached_input_tokens"], 10)
        self.assertTrue(report["totals"]["partial"])
        text = self.invoke()
        self.assertIn("1 | test #1 | tester | 2 | 2 | 0 | 0 | 25 | 6* | - | 31*", text)
        self.assertIn("All | production | Total", text)

    def test_unknown_and_unsent_are_never_reported_as_free_calls(self):
        def fail(_):
            raise RuntimeError("PRIVATE")
        self.task.update(test_repairs=1)
        payload = dict(task=dict(self.task), phase="tester")
        with self.assertRaises(RuntimeError):
            self.store.effect("model", payload, fail)
        self.state["abandoned_effects"] = [self.state.pop("pending")]
        self.state["effect_epoch"] += 1
        with self.assertRaises(NotDispatched):
            self.store.effect("model", payload, lambda _: self._unsent())
        observed = json.loads(self.invoke("--json"))["totals"]
        self.assertEqual((observed["reserved_calls"], observed["recorded_calls"],
                          observed["unknown_outcomes"], observed["not_dispatched"]), (2, 0, 1, 1))
        self.assertTrue(observed["partial"])
        self.assertIsNone(observed["reported_tokens"])

    def _unsent(self):
        raise NotDispatched("PRIVATE")

    def test_saved_receipt_takes_precedence_over_a_pending_reservation(self):
        def interrupt(_):
            raise RuntimeError("fixture")
        self.store.after_receipt = interrupt
        with self.assertRaises(RuntimeError):
            self.call({}, usage={"input_tokens": 7, "output_tokens": 2})
        totals = json.loads(self.invoke("--json"))["totals"]
        self.assertEqual((totals["reserved_calls"], totals["recorded_calls"], totals["reported_tokens"]), (1, 1, 9))
        self.assertFalse(totals["partial"])

    def test_missing_legacy_counters_are_unclassified_and_invalid_counters_fail_closed(self):
        del self.task["repairs"]
        self.call({}, usage={"input_tokens": 0})
        self.assertIn("unclassified", self.invoke())
        self.task["repairs"] = True
        self.call({}, turn=1)
        self.assertIn("Unable to validate repair usage evidence.", self.invoke("--json", expected=2))

    def test_incremental_review_exposes_only_narrowed_path_counts(self):
        incremental = dict(added_test="PRIVATE", paths=["PRIVATE/app.py", "PRIVATE/other.py"])
        retrieval = dict(change_review=dict(incremental=incremental))
        self.call({}, role="reviewer", retrieval=retrieval)
        self.assertEqual(json.loads(self.fixture.invoke("--json"))["calls"][0]["incremental_paths"], 2)
        self.assertIn("incremental review | narrowed paths 2", self.fixture.invoke())
        self.assertIn("Incremental reviews 1 | narrowed paths across requests 2", self.fixture.invoke("--summary"))
        self.call({}, turn=1, role="architect_accept", retrieval=retrieval)
        self.assertIn("Invalid incremental review", self.fixture.invoke(expected=2))
