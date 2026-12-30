"""Fresh project requests must leave room for mandatory evidence and the remaining route."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from control_plane_core import fingerprint

from agent_runtime.io import Closed, canonical, digest
from agent_runtime.project_checks import add_contract, request_extension
from agent_runtime.project_context import (
    downstream_roles, project_seeds, protect_delivery, reserve_request, reserve_tokens,
)
from agent_runtime.project_focus import focus_sources
from agent_runtime.project_forecast import _forecast, print_remaining_forecast, remaining_roles
from agent_runtime.reasoning import provider_request
from agent_runtime.token_budget import BudgetExceeded, TokenBudget
from runtime_support import goal, policy
import test_project_context as project_fixtures


class DeliveryFloor(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = policy(self.home)
        config.update(project_workflow={"independent_checks": "unittest/v1", "architect_consultation": "v1"},
                      test_paths=["tests/test_primary.py", "tests/test_extra.py"], challenge=False,
                      context_mode="indexed", path_syntax="segments-v2", auto_merge_ceiling="none",
                      adaptive_agent_graph=True)
        config["execution"]["kind"] = "podman"
        config["reasoning"]["kind"] = "codex"
        self.path = config["test_paths"][0]
        self.fixture = "# Saved fixture and primary assertions\n" * 450
        frozen = dict(edits=[dict(path=self.path, content=self.fixture)], bindings=[],
                      checks=[dict(criterion_id="AC-1", kind=k) for k in ("boundary", "malformed")])
        self.task = dict(phase="tester", risk="medium", head="b" * 40, base="a" * 40, repairs=1,
                         working_set=["app.py"], frozen_tests=frozen)
        request_extension(config, self.task, "Reject malformed metadata", ["AC-1"])
        self.state = dict(policy=config, goal=goal(), task=self.task, model_calls=12)
        self.engine = SimpleNamespace(policy=config, task=self.task, state=self.state)
        self.before = ("def read():\n    return 1\n\n\n" + "\n" * 5 +
                       "def unrelated():\n" + "    # unrelated implementation detail\n" * 300 + "    pass\n")
        self.after = self.before.replace("return 1", "return 2")
        self.engine.repo = SimpleNamespace(read=lambda rev, path: self.before.encode())
        self.ledger(320000)

    def ledger(self, total):
        config = self.state["policy"]
        settings = dict(total=total, limits={}, overhead=10000, output_reserve=2000)
        config["limits"]["tokens"] = settings
        self.engine.store = SimpleNamespace(token_budget=TokenBudget(self.home / str(total), **settings))

    def payload(self):
        review = dict(base=self.task["base"], head=self.task["head"], modified_originals=["app.py"],
                      truncated=False, modified_patch="-    return 1\n+    return 2")
        payload = dict(phase="tester", goal=self.state["goal"], task={"feedback": ["keep coverage"]},
                       sources={self.path: dict(content=self.fixture, sha256=digest(self.fixture.encode())),
                                "app.py": dict(content=self.after, sha256=digest(self.after.encode()))},
                       retrieval=dict(context_followups_remaining=5, inventory={"paths": ["unrelated"]},
                                      change_review=review))
        add_contract(self.state, payload)
        return payload

    def test_supplement_focus_keeps_tests_feedback_and_live_patch_but_skips_generic_fixtures(self):
        original = self.payload()
        view = deepcopy(original)
        before = fingerprint(self.state)
        with patch("agent_runtime.project_test_sources.test_sources", side_effect=AssertionError):
            seeds, _ = project_seeds(self.engine.policy, self.task, "tester", {}, [], repo=self.engine.repo)
        self.assertEqual(seeds, ["app.py"])
        focus_sources(self.engine, view)
        self.assertLess(len(canonical(view)), len(canonical(original)) - 8000)
        self.assertEqual(view["task"], original["task"])
        self.assertEqual(view["sources"][self.path], original["sources"][self.path])
        self.assertNotIn("inventory", view["retrieval"])
        self.assertEqual(view["retrieval"]["independent_checks"], original["retrieval"]["independent_checks"])
        self.assertIn(b"return 2", canonical(view["sources"]))
        self.assertIn(b"return 1", canonical(view["retrieval"]["change_review"]))
        self.assertEqual(fingerprint(self.state), before)

    def test_pinned_input_cannot_be_omitted_replaced_or_focused_on_explicit_read(self):
        for row in ({"content": "changed"}, {"omitted": True}):
            view = self.payload()
            view["sources"][self.path] = row
            with self.assertRaisesRegex(Closed, "frozen tests"):
                focus_sources(self.engine, view)
        with patch.dict(self.task["supplement"], frozen_hash="changed"), self.assertRaises(Closed):
            focus_sources(self.engine, self.payload())
        for option in (dict(requested_files=["app.py"]), dict(candidate_critical_paths=["app.py"]),
                       dict(context=["app.py#L1-L2"]), dict(risk="high")):
            with patch.dict(self.task, option):
                view = self.payload()
                focus_sources(self.engine, view)
                self.assertEqual(view["sources"]["app.py"]["content"], self.after)

    def test_fresh_supplement_reserves_each_later_review_before_dispatch_and_counts_tests_once(self):
        self.assertEqual(remaining_roles(self.state), ["tester", "reviewer", "architect_accept"])
        ledger = self.engine.store.token_budget
        reserve = reserve_tokens(ledger, self.state, "tester")
        rows = _forecast(self.state, remaining_roles(self.state), 10000, 2000, None)
        self.assertEqual(sum(r.base for r in rows[1:]), reserve)
        for row in rows:
            request = reserve_request(self.state, row.role)
            self.assertEqual(request["input"]["sources"][self.path]["content"], self.fixture)
            # The fixed fixture is part of the 100k source window.
            self.assertLess(row.context - row.base, (118000 - len(self.fixture)) // 3 + 2)
        self.ledger(reserve)
        ledger = self.engine.store.token_budget
        before = ledger.path.read_bytes()
        view = self.payload()
        focus_sources(self.engine, view)
        with self.assertRaises(BudgetExceeded) as error:
            protect_delivery(self.engine, view, {})
        request = provider_request(dict(view, effect_id="0" * 64))
        cost = ledger.estimate(request)
        self.assertLess(cost, reserve)
        self.assertEqual(error.exception.details["estimated"], cost + reserve)
        self.assertEqual(error.exception.details["delivery_reserve"], reserve)
        self.assertEqual(ledger.path.read_bytes(), before)
        self.ledger(cost + reserve)
        second = self.payload()
        focus_sources(self.engine, second)
        protect_delivery(self.engine, second, {})
        self.assertEqual(second, view)

    def test_consultation_reserves_return_to_role_even_when_other_chief_review_required(self):
        self.task.update(phase="chief_plan", consultation={"role": "tester"})
        self.assertEqual(remaining_roles(self.state), ["chief_plan", "tester", "reviewer", "architect_accept"])
        self.task.update(phase="await_human", resume_phase="chief_plan", risk="high",
                         consultation={"role": "architect"})
        route = remaining_roles(self.state)
        self.assertEqual(route[:2], ["chief_plan", "architect"])
        self.assertEqual(route.count("chief_plan"), 2)
        self.assertIn("tester", route)
        self.assertEqual(route[1:], downstream_roles(self.state, "chief_plan"))
        first, *later = _forecast(self.state, route, 10000, 2000, None)
        self.assertEqual(first.followup, 0)
        self.assertLessEqual(first.context - first.base, 3000)
        self.assertEqual(sum(r.base for r in later),
                         reserve_tokens(self.engine.store.token_budget, self.state, "chief_plan"))
        # Either chief request alone fits. Both share the role balance.
        cap = max(row.context for row in [first, *later] if row.role == "chief_plan")
        settings = self.engine.policy["limits"]["tokens"]
        settings["limits"] = {"chief_plan": cap}
        ledger = TokenBudget(self.home / "chief", **settings)
        with redirect_stdout(StringIO()) as output:
            print_remaining_forecast(self.state, ledger.report(), None)
        self.assertEqual(output.getvalue().count(f"exceeds role balance {cap}"), 1)

    def test_restoring_primary_after_replan_keeps_outstanding_supplement(self):
        self.task.update(phase="apply_tester", proposal=dict(restore_primary=True))
        self.assertEqual(remaining_roles(self.state), ["tester", "reviewer", "architect_accept"])
        self.task["proposal"] = {}
        self.assertEqual(remaining_roles(self.state), ["reviewer", "architect_accept"])

    def test_unaffordable_first_call_does_not_create_an_intent_or_charge(self):
        case = project_fixtures.ProjectContextTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.start(tokens=48000)
        ledger = case.engine.store.token_budget
        before = ledger.path.read_bytes()
        status = case.engine.tick()
        details = status["diagnostic"]["details"]
        self.assertEqual(details["role"], "discovery")
        self.assertGreater(details["delivery_reserve"], details["remaining"])
        self.assertEqual(case.peer.calls, [])
        self.assertIsNone(case.engine.state["pending"])
        self.assertEqual(ledger.path.read_bytes(), before)

    def test_too_small_downstream_role_cap_is_reported_as_immutable(self):
        limits = self.engine.policy["limits"]
        limits["tokens"]["limits"] = {"reviewer": 13000}
        self.engine.store.token_budget = TokenBudget(self.home / "limited", **limits["tokens"])
        with self.assertRaises(BudgetExceeded) as error:
            protect_delivery(self.engine, self.payload(), {})
        info = error.exception.details
        self.assertEqual((info["scope"], info["role"], info["deferred_by"]), ("role", "reviewer", "tester"))
        self.assertEqual(self.engine.store.token_budget.report()["charged"], 0)
