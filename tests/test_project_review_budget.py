"""Exercise review planning on public fixtures and measured request sizes."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from agent_runtime.contracts import response_schema
from agent_runtime.io import canonical
from agent_runtime.project_context import protect_delivery, reserve_request
from agent_runtime.project_forecast import (
    _priced_proposal, print_remaining_forecast, print_run_forecast, progress_estimate, status_forecast,
)
from agent_runtime.project_handoff import quality_handoff
from agent_runtime.project_review_plan import lookup_decision, plan
from agent_runtime.prompts import PROJECT_PROFILE
from agent_runtime.reasoning import provider_request
from agent_runtime.token_budget import BudgetExceeded
from control_plane_core import context_checkpoint
from scripts.history_trials import run as lab
import test_project_review_plan as plans


class PlannedReview(TestCase):
    def setUp(self):
        suite = self.suite = plans.ReviewPlanning()
        self.addCleanup(suite.doCleanups)
        suite.setUp()
        self.state, self.task, self.policy = suite.state, suite.task, suite.policy
        self.budget = suite.budget
        self.roles, self.payload = suite.roles, suite.payload
        self.payload["retrieval"]["codex_profile"] = PROJECT_PROFILE
        self.payload["memory"] = deepcopy(suite.previous)
        self.task["context_activity"][-1].update(searches=2)
        self.task.update(search_results={
            "missing": dict(matches=[], total_files=0, truncated=False),
            "positive": dict(matches=[dict(excerpt="dependency.py#L1-L1")], total_files=1, truncated=False)})
        self.payload["task"]["search_results"] = deepcopy(self.task["search_results"])

    def decision(self):
        return lookup_decision(self.state, self.budget, self.roles, self.payload, self.suite.previous)

    def test_completed_index_miss_does_not_buy_another_unfunded_planner_turn(self):
        self.assertEqual(self.decision(), (0, "surplus"))
        before = deepcopy(self.state)
        ledger = self.suite.runtime.ledger
        data = ledger.path.read_bytes()
        final = deepcopy(self.payload)
        protect_delivery(self.suite.runtime.engine, final, self.suite.previous)
        self.assertEqual(final["retrieval"]["lookup_limit"], "coordination")
        self.assertEqual(final["sources"], self.payload["sources"])
        self.assertEqual(final["task"]["search_results"], self.task["search_results"])
        options = response_schema(final)["properties"]["verdict"]["enum"]
        self.assertIn("blocked", options)
        self.assertIn("ready", options)
        self.assertNotIn("need_context", options)
        pending = dict(kind="model", request=dict(payload=final))
        with patch.dict(self.state, pending=pending), patch.object(ledger, "report", side_effect=AssertionError):
            repeat = deepcopy(self.payload)
            protect_delivery(self.suite.runtime.engine, repeat, self.suite.previous)
            self.assertEqual(repeat, final)
        self.assertEqual(self.state, before)
        self.assertEqual(ledger.path.read_bytes(), data)
        with patch.dict(self.budget, remaining=800000):
            self.assertGreater(self.decision()[0], 0)

    def test_unanswered_queries_and_unseen_files_retain_their_investigation(self):
        searches = self.task["search_results"]
        for row in (dict(matches=[]), dict(matches=[], total_files=1, truncated=True),
                    dict(matches=[], total_files=False, truncated=False)):
            with self.subTest(row=row), patch.dict(searches, missing=row):
                self.assertEqual(self.decision(), (None, "search"))
        with patch.dict(self.task["context_activity"][-1], searches=3):
            self.assertEqual(self.decision(), (None, "search"))
        with patch.dict(self.task["context_activity"][-1], files=0):
            self.assertIsNone(self.decision()[0])
        with patch.dict(self.payload["sources"]["dependency.py"], truncated=True):
            self.assertEqual(self.decision(), (None, "incomplete"))
        with patch.dict(self.task, requested_files=["absent.py"]):
            self.assertEqual(self.decision(), (None, "incomplete"))
        with patch.dict(self.policy, allowed_paths=["app.py", "other.py"]):
            self.assertEqual(self.decision(), (None, "anchors"))
        with patch.dict(self.payload, phase="developer"):
            self.assertEqual(self.decision(), (None, "search"))

    def test_earlier_projection_preserves_a_joint_review_on_a_large_product(self):
        # The same complete 43.5k target plus a 24k test window exceeds
        # the 48k planning window. Both opinions and their repeats need it.
        route = plan(self.state, self.budget, self.roles, current=True, source_bytes=81500)
        with patch.dict(self.task, memory={}):
            old = plan(self.state, self.budget, self.roles, current=True, source_bytes=81500)
        self.assertEqual(route.coordinated - old.coordinated, 4 * (67500 - 48000) // 3)
        with patch.dict(self.task["memory"], test_design=deepcopy(self.suite.previous)):
            self.assertEqual(route, plan(self.state, self.budget, self.roles, current=True, source_bytes=81500))
        with patch.dict(self.budget, remaining=old.coordinated + self.roles[0][1]):
            self.assertEqual(self.decision()[0], 0)
        with patch.dict(self.budget, remaining=route.coordinated + self.roles[0][1]):
            self.assertEqual(self.decision()[0], 1)

    def test_larger_frozen_suite_does_not_displace_production_in_the_estimate(self):
        self.task.update(phase="reviewer", frozen_tests=self.suite.frozen)
        self.task["frozen_tests"]["edits"][0]["content"] = "x" * 42000
        before = deepcopy(self.state)
        route = plan(self.state, self.budget, self.roles[-2:])
        with patch.dict(self.task, memory={}):
            smaller = plan(self.state, self.budget, self.roles[-2:])
        self.assertEqual(route.delivery - smaller.delivery, 2 * (43500 - 6000) // 3)
        self.assertEqual(self.state, before)

    def test_proposed_module_matters_before_review_without_changing_admission_or_proof(self):
        draft = deepcopy(self.suite.frozen)
        draft["edits"][0]["content"] = "PRIVATE" * 5900
        self.task.update(phase="apply_tester", proposal=draft, requested_files=[], context_rounds=0)
        self.budget.update(remaining=89631, charged=360369)
        original = deepcopy(self.state)
        minimum = reserve_request(self.state, "reviewer")
        view = _priced_proposal(self.state)
        approved = reserve_request(view, "reviewer")
        self.assertGreater(len(canonical(approved)) - len(canonical(minimum)), 41000)
        with redirect_stdout(StringIO()) as out:
            print_remaining_forecast(self.state, self.budget, None)
        for text in (progress_estimate(self.state, self.budget), str(status_forecast(self.state, self.budget)),
                     out.getvalue()):
            self.assertIn("proposed tests", text)
            self.assertNotIn("PRIVATE", text)
        self.assertIn("short", progress_estimate(self.state, self.budget))
        self.assertNotIn("sources", minimum["input"])
        self.assertEqual(self.state, original)
        with patch.dict(self.task, phase="independent_baseline", proposed_tests=draft):
            self.assertEqual(approved, reserve_request(_priced_proposal(self.state), "reviewer"))
        with patch.dict(self.task, phase="developer"):
            self.assertIs(_priced_proposal(self.state), self.state)
        with patch.dict(self.state, pending={"kind": "model"}):
            self.assertIs(_priced_proposal(self.state), self.state)

    def test_supplement_prefix_is_priced_once_and_dry_run_never_claims_verified_tests(self):
        frozen = self.suite.frozen
        path = self.policy["test_paths"][1]
        edit = dict(path=path, content="NEW TESTS")
        draft = dict(frozen, edits=[edit])
        self.task.update(phase="apply_tester", frozen_tests=frozen, supplement={"reason": "more"}, proposal=draft)
        before = deepcopy(self.state)
        projected = _priced_proposal(self.state)
        self.assertEqual(projected["task"]["frozen_tests"]["edits"], [*frozen["edits"], edit])
        self.assertNotIn("supplement", projected["task"])
        with patch.dict(self.task, phase="independent_baseline",
                        proposed_tests=dict(draft, edits=[*frozen["edits"], edit])):
            self.assertEqual(projected["task"]["frozen_tests"], _priced_proposal(self.state)["task"]["frozen_tests"])
        self.assertEqual(self.state, before)
        with redirect_stdout(StringIO()) as out:
            print_run_forecast(self.policy, self.state["goal"], {"items": [{"roles": [k for k, _ in self.roles]}]})
        self.assertIn("with joint review and test correction", out.getvalue())
        self.assertNotIn("proposed tests", out.getvalue())
        self.assertEqual(self.suite.runtime.ledger.report(), self.budget)

    def test_planner_receives_every_criterion_once_and_only_when_equivalent(self):
        row = dict(id="AC-1", text="owner criterion " * 120)
        view = dict(self.payload, criteria=[dict(row, stage="candidate")],
                    goal={"items": [{"acceptance": [row]}]})
        before = deepcopy(view)
        quality_handoff(self.suite.runtime.engine, view)
        self.assertEqual(view["criteria"], [dict(id="AC-1", stage="candidate")])
        self.assertEqual(view["goal"], before["goal"])
        self.assertGreater(len(canonical(provider_request(before))) - len(canonical(provider_request(view))), 1600)
        for saved in (before, view):
            pending = dict(kind="model", request=dict(payload=saved))
            replay = deepcopy(before)
            with patch.dict(self.state, pending=pending):
                quality_handoff(self.suite.runtime.engine, replay)
            self.assertEqual(replay, saved)
        before["criteria"][0]["text"] += "additional requirement"
        different = deepcopy(before)
        quality_handoff(self.suite.runtime.engine, different)
        self.assertEqual(different, before)

    def test_trial_forecasts_after_selecting_the_profile_before_doctor(self):
        project = Mock()
        policy = deepcopy(self.policy)
        del policy["project_workflow"]["coordinated_review"]
        phases = ["discovery", *(role for role, _ in self.roles)]
        project.inputs.return_value = (None, "head", policy, self.state["goal"], {"items": [{"roles": phases}]})
        args = SimpleNamespace(tokens=450000, calls=20, base="head")

        def verify(*_):
            self.assertIn("with joint review and test correction", stream.getvalue())
            self.assertIn("one pass | 7 calls", stream.getvalue())

        with patch.object(lab, "SOURCES", tuple(policy["allowed_paths"])), \
                patch.object(lab, "_doctor", side_effect=verify) as doctor, redirect_stdout(StringIO()) as stream:
            lab.configure(project, args, 0)
        doctor.assert_called_once()
        project.start.assert_not_called()

    def test_last_trial_shortfall_is_visible_without_reducing_required_reserves(self):
        self.task.update(phase="reviewer", frozen_tests=self.suite.frozen, requested_files=[], context_rounds=0)
        self.budget.update(remaining=89631, charged=360369)
        ledger = self.suite.runtime.ledger
        raw = ledger.path.read_bytes()
        payload = dict(self.payload, phase="reviewer", retrieval=dict(context_followups_remaining=0))

        def price(request):
            return {"reviewer": 60199, "architect_accept": 30655}[request["input"]["phase"]]

        with patch.object(ledger, "estimate", side_effect=price), patch.object(ledger, "report", return_value=self.budget):
            with self.assertRaisesRegex(BudgetExceeded, "total 90854, remaining 89631"):
                protect_delivery(self.suite.runtime.engine, deepcopy(payload), {})
            with patch.dict(self.budget, remaining=90854):
                protect_delivery(self.suite.runtime.engine, deepcopy(payload), {})
        self.assertEqual(ledger.path.read_bytes(), raw)
        self.assertIn("one pass ~", progress_estimate(self.state, self.budget))
