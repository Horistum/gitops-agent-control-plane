"""Fresh-turn economy must never spend a required call or authorize work on credit."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from agent_runtime import project_checks, project_consult
from agent_runtime.contracts import response_schema
from agent_runtime.io import Closed, digest
from agent_runtime.project_capacity import capacity
from agent_runtime.project_context import downstream_roles, protect_delivery, reserve_request, reserve_tokens
from agent_runtime.reasoning import provider_request
from agent_runtime.store import Store
from agent_runtime.token_budget import BudgetExceeded, TokenBudget
import test_project_quality_control as fixtures


class DeliveryEconomy(TestCase):
    def setUp(self):
        fixture = self.fixture = fixtures.QualityControl()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.engine, self.task, self.state = fixture.engine, fixture.task, fixture.state
        self.policy = self.engine.policy
        self.policy["project_workflow"]["delivery_economy"] = "v1"
        self.policy["test_paths"].append("tests/test_extra_two.py")
        self.state.update(model_calls=0, run_id="run", policy_hash="policy", runtime_hash="hash", effect_epoch=1)
        self.task["repairs"] = 0
        self.fixture.floor.ledger(450000)
        self.ledger = self.engine.store.token_budget

    def settle(self, roles, charged):
        # Record measured input/output in the actual ledger. Include cache as
        # a subset. Hold observed overhead stable for the boundary assertions.
        for index, role in enumerate(roles):
            cost = charged // len(roles) + int(index < charged % len(roles))
            key = "turn-" + str(index)
            self.ledger.reserve(key, role, b"x" * (3 * cost))
            self.ledger.record(key, dict(input_tokens=cost - 500, output_tokens=500, cached_input_tokens=200))
        self.state["model_calls"] = len(roles)
        self.assertEqual(self.ledger.report()["charged"], charged)

    def plan(self, phase):
        costs = [(role, self.ledger.estimate(reserve_request(self.state, role)))
                 for role in [phase, *downstream_roles(self.state, phase)]]
        return capacity(self.state, self.ledger.report(), costs)

    def view(self, phase, sources=None, previous=None):
        self.task["phase"] = phase
        request = dict(phase=phase, goal=self.state["goal"], sources=sources or {}, task={},
                       retrieval=dict(context_followups_remaining=5))
        protect_delivery(self.engine, request, previous or {})
        return request

    def test_two_repair_cycles_and_one_advice_protect_measured_capacity(self):
        self.settle(["discovery", "architect", "test_design"] + ["developer", "tester", "reviewer"] * 2, 234000)
        before, data = deepcopy(self.state), self.ledger.path.read_bytes()
        room = self.plan("reviewer")
        self.assertEqual((room.repairs, room.chief, room.protected_calls), (2, True, 7))
        self.assertGreater(room.extra_tokens, 6 * 26000)
        self.assertEqual(room.short_calls, 0)
        self.assertEqual(room.short_tokens, 0)
        self.assertLess(room.optional_tokens, 15000)
        self.assertEqual(self.state, before)
        request = self.view("reviewer")
        self.assertEqual(request["retrieval"]["context_followups_remaining"], 0)
        fields = response_schema(request)["properties"]
        self.assertNotIn("need_context", fields["verdict"]["enum"])
        self.assertIn("fix", fields["verdict"]["enum"])
        self.assertIn("replan", fields["verdict"]["enum"])
        self.assertEqual(fields["requested_files"]["maxItems"], 0)
        self.assertEqual(self.ledger.path.read_bytes(), data)
        # One spent repair releases only that cycle. An already consulted
        # reviewer cannot reserve another advice call for the same problem.
        self.task.update(repairs=1, consultations=[{"role": "reviewer"}])
        later = self.plan("reviewer")
        self.assertEqual((later.repairs, later.chief, later.extra_calls), (1, False, 3))
        self.assertEqual(later.extra_tokens, 3 * 26000)
        self.task["repairs"] = 2
        self.assertEqual(self.plan("reviewer").extra_tokens, 0)

    def test_exact_five_call_return_and_no_unfunded_mandatory_consultation(self):
        self.task["repairs"] = 1
        self.settle(["developer", "tester", "reviewer"] * 5, 300000)
        before = self.ledger.path.read_bytes()
        self.assertTrue(self.fixture.refer())
        payload = project_consult._payload(self.engine)
        project_consult._admit(self.engine, payload)
        self.assertEqual(payload["retrieval"]["architect_consultation"]["routes"], {"fix": "developer"})
        self.assertIsNone(self.plan("chief_plan"))
        self.state["model_calls"] += 1
        with self.assertRaisesRegex(Closed, "Insufficient calls"):
            project_consult._payload(self.engine)
        self.assertEqual(self.ledger.path.read_bytes(), before)
        self.assertEqual(self.task["phase"], "chief_plan")
        self.assertEqual(self.task["repairs"], 1)

    def test_only_discretionary_advice_yields_to_measured_return_cost(self):
        self.task["repairs"] = 1
        self.settle(["developer", "tester", "reviewer"] * 5, 355000)
        before = self.ledger.path.read_bytes()
        self.assertFalse(self.fixture.refer())
        self.assertNotIn("consultation", self.task)
        self.assertEqual(self.task["consultation_skips"][0]["code"], "TOKEN_BUDGET_EXHAUSTED")
        self.assertEqual(self.task["phase"], "reviewer")
        # A real blocker requires a decision. A cheaper bare minimum still
        # fits, and outstanding correctness evidence forbids a ready route.
        self.assertTrue(project_consult.request(self.engine, "reviewer", "Need advice"))
        payload = project_consult._payload(self.engine)
        project_consult._admit(self.engine, payload)
        self.assertEqual(payload["retrieval"]["architect_consultation"]["routes"], {"fix": "developer"})
        self.assertEqual(self.ledger.path.read_bytes(), before)

    def test_real_shortfall_preserves_ledger_and_required_supplement(self):
        self.settle(["developer", "tester", "reviewer"] * 5, 398455)
        self.task["repairs"] = 2
        project_checks.request_extension(self.policy, self.task, "Reject an inconsistent request", ["AC-1"])
        self.assertEqual(downstream_roles(self.state, "developer"), ["tester", "reviewer", "architect_accept"])
        self.assertEqual(self.ledger.report()["remaining"], 51545)
        before = self.ledger.path.read_bytes()
        with self.assertRaises(BudgetExceeded) as error:
            self.view("developer")
        details = error.exception.details
        self.assertEqual(details["delivery_reserve"], reserve_tokens(self.ledger, self.state, "developer"))
        self.assertGreater(details["estimated"], details["remaining"])
        self.assertEqual(self.ledger.path.read_bytes(), before)
        self.assertNotIn("pending", self.state)
        self.assertEqual(self.state["model_calls"], 15)

    def test_short_route_keeps_one_essential_lookup_when_only_one_whole_cycle_fits(self):
        self.task.pop("frozen_tests")
        self.state["model_calls"] = 1
        for calls, expected, protected in [(7, 0, 0), (8, 1, 0), (10, 0, 3), (11, 1, 3), (14, 1, 6), (15, 1, 7)]:
            with self.subTest(calls=calls):
                self.policy["limits"]["model_calls"] = calls
                room = self.plan("architect")
                self.assertEqual(room.protected_calls, protected)
                self.assertEqual(self.view("architect")["retrieval"]["context_followups_remaining"], expected)
        self.policy["limits"]["model_calls"] = 11
        self.engine.store.token_budget = None
        self.policy["limits"].pop("tokens")
        self.assertEqual(self.view("architect")["retrieval"]["context_followups_remaining"], 1)

    def test_optional_import_does_not_spend_role_balance_needed_by_future_development(self):
        self.task["repairs"] = 1
        self.task.pop("frozen_tests")
        request = self.view("developer")
        current = self.ledger.estimate(provider_request(dict(request, effect_id="0" * 64)))
        repair = self.ledger.estimate(reserve_request(self.state, "developer"))
        settings = self.policy["limits"]["tokens"]
        settings["limits"] = {"developer": current + repair + 20}
        self.engine.store.token_budget = TokenBudget(self.fixture.floor.home / "limited", **settings)
        with patch("agent_runtime.project_handoff.shared_sources",
                   return_value={"optional.py": {"content": "code" * 1400}}):
            request = self.view("developer")
        self.assertEqual(request["sources"], {})
        self.assertEqual(request["retrieval"]["context_followups_remaining"], 0)
        self.assertEqual(self.engine.store.token_budget.report()["reserved"], 0)

    def test_prior_excerpts_require_complete_coverage_of_the_same_revision(self):
        self.task.update(requested_files=["app.py"], context_activity=[dict(kind="need_context")])
        sources = {"app.py": dict(content="first\nsecond\nlast\n", sha256="blob")}
        previous = {"sources": {f"app.py#L{i}-L{i}": dict(
            sha256="blob", observed_sha256="slice", excerpt=dict(start=i, end=i)) for i in [1, 3]}}
        self.assertNotIn("stalled", self.view("developer", sources, previous)["retrieval"])
        previous["sources"]["app.py#L2-L2"] = dict(sha256="blob", observed_sha256="slice", excerpt=dict(start=2, end=2))
        self.assertTrue(self.view("developer", sources, previous)["retrieval"]["stalled"])
        sources["app.py"]["sha256"] = "next"
        self.assertNotIn("stalled", self.view("developer", sources, previous)["retrieval"])

    def test_final_architect_view_survives_replay_with_a_pending_ledger_entry(self):
        self.policy["allowed_paths"] = ["app.py"]
        self.task.pop("frozen_tests")
        self.task.update(phase="architect", requested_files=["other.py"], context_rounds=1,
                         context_activity=[dict(kind="need_context")])
        self.engine.goal["objective"] = "Check value"
        text = self.fixture.floor.before.replace("def read", "def value")
        sha = digest(text.encode())
        sources = {"app.py": dict(content=text, sha256=sha), "other.py": dict(content="pass", sha256="other")}
        previous = {"sources": {"app.py": dict(sha256=sha, observed_sha256=sha)}}

        def quote():
            return self.view("architect", deepcopy(sources), previous)

        self.assertIn("planning_excerpts", quote()["retrieval"])
        self.state["model_calls"] = 7
        self.engine.store = Store(self.fixture.floor.home, self.state)
        self.engine.store.token_budget = self.ledger
        request = quote()
        self.assertTrue(request["retrieval"]["final_architect_turn"])
        self.assertEqual(request["sources"], sources)
        self.assertNotIn("planning_excerpts", request["retrieval"])
        result = dict(usage={"input_tokens": 23, "output_tokens": 15})
        with patch.object(self.engine.store, "after_receipt", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.store.effect("model", request, lambda _: result)
        self.engine.store = Store(self.fixture.floor.home)
        self.engine.store.token_budget = self.ledger
        self.engine.state = self.state = self.engine.store.state
        self.engine.task = self.task = self.state["task"]
        self.assertEqual(quote(), request)
        self.assertEqual(self.engine.store.effect("model", quote(), lambda _: self.fail("duplicate")), result)
        self.assertEqual(self.ledger.report()["charged"], 38)
