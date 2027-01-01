"""Reproduce the 450k review shortfall without contacting a model."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from agent_runtime.controller import Controller
from agent_runtime.project_coordination import _affordable
from agent_runtime.io import canonical, digest
from agent_runtime.project_context import protect_delivery
from agent_runtime.project_context_report import _row, _summary
from agent_runtime.project_forecast import progress_estimate
from agent_runtime.project_map import MAX_BYTES, navigation
from agent_runtime.project_review_plan import lookup_decision, plan
from agent_runtime.prompts import PROJECT_PROFILE
from control_plane_core import context_checkpoint
import test_project_autonomous as delivery
import test_project_dependency_windows as dependencies


def source(size):
    text = "a" * size
    return dict(content=text, sha256=digest(text.encode()))


class ReviewPlanning(TestCase):
    def setUp(self):
        suite = delivery.AutonomousDelivery()
        self.addCleanup(suite.doCleanups)
        suite.setUp()
        self.runtime, self.policy, self.task = suite.runtime, suite.policy, suite.task
        self.state = self.runtime.state
        self.policy.update(allowed_paths=["app.py"])
        self.policy["project_workflow"]["coordinated_review"] = "v1"
        self.runtime.settle(["discovery", "architect"], 30214)
        self.budget = self.runtime.ledger.report()
        self.roles = [("architect", 45113), ("test_design", 14808), ("developer", 14776),
                      ("tester", 16512), ("reviewer", 15283), ("architect_accept", 15292)]
        self.payload = dict(phase="architect", task={}, goal=self.state["goal"],
                            retrieval=dict(context_followups_remaining=5),
                            sources={"app.py": source(43500), "dependency.py": source(38000)})
        self.previous = context_checkpoint({}, revision="rev", phase="architect", summary="Plan",
                                           sources={"app.py": self.payload["sources"]["app.py"]},
                                           requests={}, facts={})
        self.frozen = self.task["frozen_tests"]
        self.task.update(phase="architect", risk="medium", context_rounds=1,
                         context_activity=[dict(kind="need_context", searches=0, files=1)],
                         requested_files=["dependency.py"], frozen_tests=None, working_set=[],
                         memory={"architect": self.previous}, test_repairs=0)

    def limit(self):
        return lookup_decision(self.state, self.budget, self.roles, self.payload, self.previous)[0]

    def test_decide_after_delivering_dependencies_and_replay_without_repricing(self):
        state = deepcopy(self.state)
        ledger = self.runtime.ledger.path.read_bytes()
        self.assertIn("joint review", progress_estimate(self.state, self.budget))
        self.assertEqual(self.limit(), 0)
        first = deepcopy(self.payload)
        protect_delivery(self.runtime.engine, first, self.previous)
        self.assertEqual(first["retrieval"]["lookup_limit"], "coordination")
        self.assertTrue(first["retrieval"]["final_architect_turn"])
        self.assertEqual(first["sources"], self.payload["sources"])
        self.assertEqual(self.state, state)
        self.assertEqual(self.runtime.ledger.path.read_bytes(), ledger)
        pending = dict(kind="model", request=dict(payload=first))
        replay = deepcopy(self.payload)
        with patch.dict(self.state, pending=pending), patch.object(self.runtime.ledger, "report",
                                                                  side_effect=AssertionError):
            protect_delivery(self.runtime.engine, replay, self.previous)
        self.assertEqual(replay, first)

    def test_ledger_of_first_review_exposes_cost_of_deferring_the_second_opinion(self):
        # Recorded charges from the previous trial, through the first review.
        charges = [7880, 22334, 32977, 28123, 35301, 16909, 32989, 17521, 42819, 37734, 39878]
        report = dict(remaining=450000 - sum(charges), by_role={
            "tester": dict(reserved=1, charged=charges[-2]),
            "reviewer": dict(reserved=1, charged=charges[-1])})
        # Repricing a full cycle with those observations includes two
        # reviews, two acceptances and one supplemental tester.
        self.task.update(phase="reviewer", frozen_tests=self.frozen)
        self.state["model_calls"] = len(charges)
        route = plan(self.state, report, self.roles[-2:])
        self.assertEqual((route.calls, route.coordinated), (5, 4 * 39878 + 37734))
        # reviewer has already been paid for. Check the real collection
        # gate at each side of its threshold with a small blind envelope.
        engine = Controller.__new__(Controller)
        engine.policy = self.policy
        engine.store = SimpleNamespace(state=self.state, token_budget=self.runtime.ledger)
        engine.model_payload = lambda *args: dict(phase="architect_accept", goal=self.state["goal"],
                                                  task={}, retrieval={})
        batch = dict(review=dict(summary="Missing controls", findings=[
            dict(kind="testing", severity="medium", description="Check matched copies.")],
            acceptance_evidence=[dict(criterion_id="AC-1", status="gap")]))
        needed = route.coordinated - charges[-1]
        self.assertEqual(needed, 157368)
        remaining = report["remaining"]
        self.assertEqual(remaining - needed, -21833)
        before = deepcopy(self.state)
        with patch.object(engine.store.token_budget, "report", return_value=report):
            for balance, expected in ((remaining, False), (needed - 1, False), (needed, True),
                                      (remaining + sum(charges[2:4]), True)):
                report["remaining"] = balance
                self.assertEqual(_affordable(engine, batch), expected)
        self.assertEqual(self.state, before)
        self.assertEqual(plan(self.state, report, self.roles[-1:]).coordinated, 0)
        with patch.dict(self.policy, test_paths=["tests/test_primary.py"]):
            self.assertEqual(plan(self.state, report, self.roles[-2:]).coordinated, 0)

    def test_never_force_a_decision_on_absent_evidence_or_a_repair(self):
        self.assertEqual(lookup_decision(self.state, self.budget, self.roles, self.payload, {}), (None, "initial"))
        for change in (dict(requested_files=["missing.py"]), dict(risk="high"), dict(critical=True),
                       dict(context_activity=[dict(kind="need_context", searches=1)]),
                       dict(repairs=1), dict(test_repairs=1), dict(consultation={"role": "tester"})):
            with self.subTest(change=change), patch.dict(self.task, change):
                self.assertIsNone(self.limit())
        with patch.dict(self.payload["sources"]["app.py"], truncated=True):
            self.assertIsNone(self.limit())
        with patch.dict(self.policy["project_workflow"], coordinated_review="off"):
            self.assertIsNone(self.limit())

    def test_releases_room_for_small_products_and_respects_both_caps(self):
        with patch.dict(self.budget, remaining=700000):
            self.assertGreater(self.limit(), 0)
            with patch.dict(self.policy["limits"], model_calls=13):
                self.assertEqual(self.limit(), 0)
            with patch.dict(self.policy["limits"]["tokens"], limits={"tester": 70000}), \
                    patch.dict(self.budget["by_role"], tester=dict(remaining=70000)):
                self.assertEqual(self.limit(), 0)
        with patch.dict(self.task, memory={}), patch.dict(
                self.payload, sources={"app.py": source(80), "dependency.py": source(40)}):
            self.assertGreater(self.limit(), 0)

    def test_review_summary_has_counts_without_issue_text_or_phantom_final_turns(self):
        payload = dict(phase="reviewer", task={}, sources={},
                       retrieval=dict(context_followups_remaining=1, lookup_limit="coordination"))
        findings = [dict(kind=kind, severity=severity, description="PRIVATE")
                    for kind, severity in (("testing", "medium"), ("security", "critical"),
                                           ("evidence", "high"), ("architecture", "low"))]
        row = _row(dict(payload=payload, epoch=1, attempt=1),
                   dict(result=dict(verdict="fix", findings=findings)), "recorded", {})
        self.assertNotIn("PRIVATE", str(row))
        row.update(repeated_source_bytes=0, new_bytes=0)
        with redirect_stdout(StringIO()) as out:
            _summary([row])
        self.assertIn("product 1 | proof 2 | advisory 1", out.getvalue())
        self.assertNotIn("Final turns", out.getvalue())


class SymbolIndex(TestCase):
    def test_exact_git_ranges_without_critical_imports_or_hidden_tests(self):
        case = dependencies.Dependencies()
        self.addCleanup(case.doCleanups)
        case.setUp()
        sources = case.repo.context(case.task["head"], case.files, 100000)
        payload = dict(phase="architect", sources=sources, retrieval=dict(codex_profile=PROJECT_PROFILE))
        before = deepcopy(payload)
        hints = navigation(case.engine, payload)
        self.assertIn(["summarize_queue", 1, 3], hints[case.api])
        self.assertIn(["Queue.get_message", 4, 5], hints[case.storage])
        self.assertLessEqual(len(canonical(hints)), MAX_BYTES)
        self.assertFalse(any(path.startswith("tests/") for path in hints))
        (case.product / case.storage).write_text("raise AssertionError('Do not inspect working tree')")
        self.assertEqual(hints, navigation(case.engine, payload))
        self.assertEqual(payload, before)
        with patch.dict(case.policy, critical_paths=[case.storage]):
            self.assertNotIn(case.storage, navigation(case.engine, payload))
        with patch.dict(case.task, critical=True):
            self.assertEqual(navigation(case.engine, payload), {})
