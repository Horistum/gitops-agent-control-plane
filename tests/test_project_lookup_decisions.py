"""Price another read against actual scheduled evidence, including the first review."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from agent_runtime.context import search_excerpts
from agent_runtime.contracts import response_schema
from agent_runtime.io import Closed
from agent_runtime.project_context import protect_delivery
from agent_runtime.project_review_plan import lookup_decision
from agent_runtime.prompts import PROJECT_PROFILE
from agent_runtime.reasoning import provider_request
import test_project_review_plan as plans
import test_project_context_report as reports


class LookupDecisions(TestCase):
    def setUp(self):
        suite = self.suite = plans.ReviewPlanning()
        self.addCleanup(suite.doCleanups)
        suite.setUp()
        self.state, self.task, self.view = suite.state, suite.task, suite.payload
        self.view["retrieval"]["codex_profile"] = PROJECT_PROFILE
        self.view["memory"] = deepcopy(suite.previous)

    def turn(self, previous=None):
        out = deepcopy(self.view)
        protect_delivery(self.suite.runtime.engine, out, self.suite.previous if previous is None else previous)
        return out

    def schedule(self):
        def hit(path):
            return dict(path=path, excerpt=path + "#L1-L1")
        searches = {"symbol": dict(matches=[hit("app.py"), hit("more.py")]),
                    "dependency": dict(matches=[hit("dependency.py"), hit("other.py")])}
        selectors = search_excerpts(searches)
        self.assertEqual(selectors, ["app.py#L1-L1", "dependency.py#L1-L1"])
        self.task["context_activity"][-1].update(searches=2)
        self.task.update(requested_files=["dependency.py", *selectors], search_results=searches)

    def test_scheduled_reads_and_extra_search_locations_are_not_the_same_cost(self):
        self.schedule()
        self.view["sources"]["prior.py"] = dict(omitted=True)
        self.assertEqual(self.suite.limit(), 0)
        out = self.turn()
        self.assertEqual(out["retrieval"]["lookup_limit"], "coordination")
        self.assertEqual(out["retrieval"]["context_followups_remaining"], 0)
        self.assertEqual(out["sources"], self.view["sources"])
        self.assertNotIn("need_context", response_schema(out)["properties"]["verdict"]["enum"])
        self.assertIn("blocked", response_schema(out)["properties"]["verdict"]["enum"])
        self.assertEqual(len(out["sources"]), 3)
        # Asking for a secondary hit explicitly makes its content mandatory.
        self.task["requested_files"].append("more.py#L1-L1")
        self.assertIsNone(self.suite.limit())
        self.view["sources"]["more.py"] = plans.source(60)
        self.assertEqual(self.suite.limit(), 0)

    def test_no_claim_of_delivery_on_missing_primary_target_or_unresolved_search(self):
        self.schedule()
        def reason():
            return lookup_decision(self.state, self.suite.budget, self.suite.roles, self.view,
                                   self.suite.previous)[1]
        with patch.dict(self.task["search_results"]["dependency"], matches=[]):
            self.assertEqual(reason(), "search")
        with patch.dict(self.task["search_results"]["dependency"]["matches"][0], excerpt="b.py#L1-L2"):
            self.assertEqual(reason(), "incomplete")
        with patch.dict(self.task, context=["owner.py"]):
            self.assertEqual(reason(), "incomplete")
        with patch.dict(self.view["sources"]["dependency.py"], truncated=True):
            self.assertEqual(reason(), "incomplete")
        with patch.dict(self.suite.policy, allowed_paths=["app.py", "other.py"]):
            self.assertEqual(reason(), "anchors")

    def test_retained_allowance_has_no_prompt_cost_and_replays_without_a_new_quote(self):
        self.schedule()
        self.task["requested_files"].append("more.py")
        first = self.turn()
        self.assertEqual(first["retrieval"]["lookup_reason"], "incomplete")
        self.assertGreater(first["retrieval"]["context_followups_remaining"], 0)
        clean = deepcopy(first)
        del clean["retrieval"]["lookup_reason"]
        self.assertEqual(provider_request(clean), provider_request(first))
        for original in (first, clean):
            pending = dict(kind="model", request=dict(payload=original))
            with patch.dict(self.state, pending=pending), patch.object(
                    self.suite.runtime.ledger, "report", side_effect=AssertionError):
                self.assertEqual(self.turn(), original)
        first["retrieval"]["lookup_reason"] = "PRIVATE"
        with patch.dict(self.state, pending=dict(kind="model", request=dict(payload=first))):
            with self.assertRaisesRegex(Closed, "lookup allowance"):
                self.turn()

    def test_first_complete_review_keeps_repair_funds_and_its_right_to_block(self):
        self.task.update(phase="reviewer", frozen_tests=self.suite.frozen, context_rounds=0,
                         requested_files=[], context_activity=[], memory={})
        self.state["model_calls"] = 11
        frozen, = self.task["frozen_tests"]["edits"]
        self.view.update(phase="reviewer")
        self.view["sources"][frozen["path"]] = dict(content=frozen["content"])
        self.view["retrieval"]["change_review"] = dict(base=self.task["base"], head=self.task["head"],
            changed=["app.py", frozen["path"]], truncated=False)
        # Before the first review, 144,033 left. A speculative reread must
        # not buy its way in by counting the prior developer and tester as free.
        budget = dict(remaining=144033, calibrated_overhead=10000, by_role={
            "developer": dict(reserved=2, charged=60729), "tester": dict(reserved=2, charged=74180)})
        roles = [("reviewer", 38847), ("architect_accept", 25000)]
        def limit():
            return lookup_decision(self.state, budget, roles, self.view, {})[0]
        self.assertEqual(limit(), 0)
        with patch.dict(self.view["retrieval"]["change_review"], truncated=True):
            self.assertIsNone(limit())
        with patch.dict(self.view["sources"], {frozen["path"]: dict(omitted=True)}):
            self.assertIsNone(limit())
        with patch.dict(self.task, risk="high"):
            self.assertIsNone(limit())
        with patch.dict(budget, remaining=750000):
            self.assertGreater(limit(), 0)
            # A healthy global balance cannot pay a third review from a
            # role budget that covers just the initial and fresh reviews.
            with patch.dict(self.suite.policy["limits"]["tokens"]["limits"], reviewer=120000):
                with patch.dict(budget["by_role"], reviewer=dict(reserved=0, remaining=100000)):
                    self.assertEqual(limit(), 0)
                    budget["by_role"]["reviewer"]["remaining"] = 3 * roles[0][1]
                    self.assertEqual(limit(), 1)
        with patch.object(self.suite.runtime.ledger, "report", return_value=budget):
            result = self.turn({})
        self.assertEqual(result["retrieval"]["context_followups_remaining"], 0)
        choices = response_schema(result)["properties"]["verdict"]["enum"]
        self.assertNotIn("need_context", choices)
        for option in ("blocked", "fix", "ready"):
            self.assertIn(option, choices)


class Reporting(TestCase):
    def test_explain_granted_lookups_and_distinguish_them_from_actual_spending(self):
        suite = reports.ContextReportTests()
        self.addCleanup(suite.doCleanups)
        suite.setUp()
        suite.call({}, ask=["app.py"], retrieval=dict(lookup_reason="initial", context_followups_remaining=2))
        suite.call({"app.py": dict(content="x")}, turn=1, verdict="ready",
                   retrieval=dict(lookup_reason="surplus", context_followups_remaining=1))
        self.assertIn("lookup allowed | first opportunity", suite.invoke())
        text = suite.invoke("--summary")
        self.assertIn("Lookup requests 1 | first opportunity", text)
        self.assertNotIn("estimated room beyond", text)
        suite.call({}, turn=2, retrieval=dict(lookup_reason="PRIVATE", context_followups_remaining=1))
        self.assertIn("Invalid lookup allowance", suite.invoke("--json", expected=2))
