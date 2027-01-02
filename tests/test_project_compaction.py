"""Reproduce the shortfall at a second review using the real ledger and effect journal."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from agent_runtime.io import Closed, canonical, digest
from agent_runtime.project_checks import add_contract
from agent_runtime.project_compaction import compact
from agent_runtime.project_context import protect_delivery, reserve_tokens
from agent_runtime.project_focus import focus_sources
from agent_runtime.project_windows import prefer_requested_windows
from agent_runtime.reasoning import provider_request
from agent_runtime.store import Store
from agent_runtime.token_budget import BudgetExceeded
import test_project_delivery_reserve as fixtures


class AdaptiveDelivery(TestCase):
    def setUp(self):
        trial = self.trial = fixtures.DeliveryFloor()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        self.engine, self.task = trial.engine, trial.task
        self.engine.policy["project_workflow"]["quality_control"] = "v2"
        self.task.pop("supplement")
        # A separate module was repaired. This dispatcher was already read in
        # full on the first review and did not change again in this revision.
        trial.before = (
            "def unused():\n" + "    # helper for a different operation\n" * 250 +
            "    return None\n\n"
            "def relevant():\n    return validator()\n\n"
            "def validator():\n    return 2\n\n"
            "def dispatch(op):\n"
            "    if op in ('one', 'two'):\n        return unused()\n"
            "    if op == 'three':\n        return 1\n"
            "    return None\n")
        trial.after = trial.before.replace("return 1", "return relevant()")
        sha = digest(trial.after.encode())
        meta = dict(sha256=sha, observed_sha256=sha)
        proof = dict(base=self.task["base"], spec_hash="spec", passed=True)
        self.task.update(phase="reviewer", spec_hash="spec", id="task", attempt=1,
                         memory={"reviewer": {"sources": {"app.py": meta}}},
                         acceptance={"passed": True}, obligations={"passed": True},
                         candidate_evidence=dict(proof, head=self.task["head"]),
                         independent_baseline=dict(proof, head="original-with-tests"))
        self.engine.state.update(run_id="run", policy_hash="policy", runtime_hash="hash", effect_epoch=1)
        self.original = {trial.path: dict(content=trial.fixture, sha256=digest(trial.fixture.encode())),
                         "app.py": dict(content=trial.after, sha256=sha)}
        self.review = dict(base=self.task["base"], head=self.task["head"], changed=list(self.original),
                           modified_originals=["app.py"], truncated=False,
                           modified_patch="-        return 1\n+        return relevant()")
        self.base = dict(phase="reviewer", goal=trial.state["goal"], task={"feedback": ["keep coverage"]},
                         sources=self.original, memory={}, retrieval=dict(context_followups_remaining=5,
                         quality_handoff={"frozen_modules": 1}, change_review=self.review))
        add_contract(trial.state, self.base)
        payload = self.prepare()
        protect_delivery(self.engine, payload, {})
        self.full = self.cost(payload)
        self.reserve = reserve_tokens(self.engine.store.token_budget, trial.state, "reviewer")
        self.limit = self.full + self.reserve - 1970
        trial.ledger(self.limit)

    def prepare(self):
        payload = deepcopy(self.base)
        focus_sources(self.engine, payload)
        return payload

    def cost(self, payload):
        request = provider_request(dict(payload, effect_id="0" * 64))
        return self.engine.store.token_budget.estimate(request)

    def quote(self):
        payload = self.prepare()
        protect_delivery(self.engine, payload, {}, original_sources=self.original)
        return payload

    def test_second_review_fits_without_a_new_turn_or_reducing_required_evidence(self):
        ledger = self.engine.store.token_budget
        before = ledger.path.read_bytes()
        approved = self.quote()
        self.assertEqual(ledger.path.read_bytes(), before)
        self.assertGreater(self.full - self.cost(approved), 1970)
        self.assertLessEqual(self.cost(approved) + self.reserve, self.limit)
        tag = approved["retrieval"]["delivery_compaction"]
        self.assertEqual(tag["level"], "repair")
        self.assertGreater(tag["saved_bytes"], 5910)
        self.assertEqual(approved["retrieval"]["context_followups_remaining"], 0)
        self.assertEqual(approved["task"], self.base["task"])
        for key in ("independent_checks", "quality_handoff"):
            self.assertEqual(approved["retrieval"][key], self.base["retrieval"][key])
        self.assertEqual(approved["retrieval"]["change_review"]["modified_patch"], self.review["modified_patch"])
        self.assertEqual(approved["sources"][self.trial.path], self.original[self.trial.path])
        visible = canonical(approved["sources"])
        for fragment in (b"return unused()", b"def relevant()", b"def validator()", b"return relevant()"):
            self.assertIn(fragment, visible)
        self.assertNotIn(b"helper for a different operation", visible)

    def test_no_reduction_of_first_or_high_risk_review_explicit_reads_and_incomplete_evidence(self):
        meta = self.task["memory"]["reviewer"]["sources"]["app.py"]
        for obj, change in (
                (self.task, dict(repairs=0)), (self.task, dict(memory={})), (meta, dict(observed_sha256="other")),
                (self.task, dict(critical=True)), (self.task, dict(candidate_critical_paths=["app.py"])),
                (self.task, dict(risk="high")), (self.task, dict(context=["app.py#L1-L5"])),
                (self.task, dict(requested_files=["app.py"])), (self.task, dict(context_rounds=1)),
                (self.task, dict(obligations={})), (self.task["candidate_evidence"], dict(head="old")),
                (self.review, dict(truncated=True)), (self.engine.policy["project_workflow"], dict(quality_control="v1"))):
            with self.subTest(change=change), patch.dict(obj, change), self.assertRaises(BudgetExceeded):
                self.quote()
        self.assertEqual(self.engine.store.token_budget.report()["reserved"], 0)

    def test_insufficient_even_after_compaction_keeps_delivery_floor_and_ledger_untouched(self):
        cost = self.cost(self.quote())
        self.trial.ledger(cost + self.reserve - 1)
        ledger = self.engine.store.token_budget
        before = ledger.path.read_bytes()
        with self.assertRaises(BudgetExceeded) as error:
            self.quote()
        self.assertEqual(error.exception.details["delivery_reserve"], self.reserve)
        self.assertEqual(error.exception.details["estimated"], cost + self.reserve)
        self.assertEqual(ledger.path.read_bytes(), before)

    def test_durable_receipt_rebuilds_after_crash_without_dispatch_or_double_charge(self):
        ledger = self.engine.store.token_budget
        store = self.engine.store = Store(self.trial.home, self.engine.state)
        store.token_budget = ledger
        payload = self.quote()
        result = dict(usage={"input_tokens": 37, "output_tokens": 12})
        with patch.object(store, "after_receipt", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            store.effect("model", payload, lambda _: result)
        self.assertEqual(ledger.report()["unknown"], 1)
        store = self.engine.store = Store(self.trial.home)
        store.token_budget = ledger
        self.engine.state, self.engine.task = store.state, store.state["task"]
        tag = store.state["pending"]["request"]["payload"]["retrieval"]["delivery_compaction"]
        with patch.dict(tag, saved_bytes=tag["saved_bytes"] + 1), self.assertRaisesRegex(Closed, "reproduce"):
            self.quote()
        replay = self.quote()
        self.assertEqual(payload, replay)
        self.assertEqual(store.effect("model", replay, lambda _: self.fail("redispatched")), result)
        self.assertEqual(ledger.report()["charged"], 49)
        self.assertEqual(ledger.report()["reserved"], 1)

    def test_only_exact_developer_echoes_leave_the_window_and_neighbors_keep_line_numbers(self):
        self.task.update(phase="developer")
        body = "    # řádek\r\n" * 100
        text = "def fn():\r\n" + body + "    return 2"
        region = dict(id="immutable", first_line=2, line_count=100, path="app.py",
                      whole_file=False, new_file=False, content=body)
        row = dict(content=text, sha256=digest(text.encode()), excerpt=dict(start=1, end=102, total_lines=102))
        raw = dict(phase="developer", sources={"app.py#L1-L102": row}, memory={},
                   retrieval={"editable_regions": [region]})
        view = compact(self.engine, raw, {}, None)
        self.assertEqual(view["retrieval"]["editable_regions"], [region])
        parts = view["sources"]
        self.assertEqual(set(parts), {"app.py#L1-L1", "app.py#L102-L102"})
        self.assertEqual(parts["app.py#L1-L1"]["content"] + body + parts["app.py#L102-L102"]["content"], text)
        for obj, change in ((region, dict(content=body.replace("ř", "r"))), (region, dict(new_file=True)),
                            (region, dict(whole_file=True)), (self.task, dict(context=["app.py"])),
                            (self.task, dict(requested_files=["app.py#L1-L2"])),
                            (self.engine.policy["limits"], dict(context_files=1))):
            with self.subTest(change=change), patch.dict(obj, change):
                self.assertIsNone(compact(self.engine, raw, {}, None))

    def test_repeated_optional_dependency_can_drop_but_not_its_explicit_selector(self):
        self.task.update(phase="test_design", requested_files=["app.py#L1-L10"])
        self.task.pop("frozen_tests")
        previous = dict(sources={"reference.py": self.task["memory"]["reviewer"]["sources"]["app.py"]})
        row = self.original["app.py"]
        raw = dict(phase="test_design", goal=self.trial.state["goal"], sources={"app.py": row, "reference.py": row},
                   retrieval={"context_followups_remaining": 5}, memory={"sources": {}})
        reserve = reserve_tokens(self.engine.store.token_budget, self.trial.state, "test_design")
        self.trial.ledger(self.cost(raw) + reserve - 1000)
        payload = deepcopy(raw)
        protect_delivery(self.engine, payload, previous)
        self.assertEqual(payload["retrieval"]["delivery_compaction"]["level"], "optional")
        self.assertEqual(payload["omitted_paths"], ["reference.py"])
        self.assertEqual(payload["memory"], previous)
        self.assertEqual(payload["sources"], {"app.py": row})
        self.task["requested_files"].append("reference.py#L2-L5")
        with self.assertRaises(BudgetExceeded):
            protect_delivery(self.engine, deepcopy(raw), previous)
        retained = ["reference.py", "app.py"]
        self.assertEqual(prefer_requested_windows(self.task, "test_design", retained, previous), ["app.py"])
        self.assertEqual(prefer_requested_windows(self.task, "test_design", retained, {}), retained)
        self.assertEqual(prefer_requested_windows(self.task, "reviewer", retained, previous), retained)
