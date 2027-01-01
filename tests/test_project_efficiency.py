"""Replays of an expensive plan and a rotating lookup set. No network or provider."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from agent_runtime import project_consult as chief
from agent_runtime.contracts import response_schema
from agent_runtime.io import Closed, canonical, digest
from agent_runtime.project_capacity import capacity
from agent_runtime.project_context import protect_delivery
from agent_runtime.project_efficiency import converged
from agent_runtime.prompts import PROJECT_PROFILE
from agent_runtime.reasoning import provider_request
from control_plane_core import context_checkpoint
import test_project_autonomous as delivery
import test_project_context_report as reports


def blob(text):
    return dict(content=text, sha256=digest(text.encode()))


class Allocation(TestCase):
    def setUp(self):
        suite = delivery.AutonomousDelivery()
        self.addCleanup(suite.doCleanups)
        suite.setUp()
        runtime = self.runtime = suite.runtime
        self.policy = suite.policy
        self.policy["project_workflow"]["coordinated_review"] = "v1"
        self.task = suite.task
        self.task.update(phase="developer", frozen_tests=None, head=self.task["base"],
                         edit_regions=dict(head=self.task["base"], spans=[]))
        runtime.settle(["discovery"] + ["architect"] * 5 + ["test_design"] * 2, 190000)
        self.work = [("developer", 28000), ("tester", 16500), ("reviewer", 15000),
                     ("architect_accept", 15000)]

    def test_expensive_planning_leaves_one_read_and_a_complete_source_repair(self):
        budget = self.runtime.ledger.report()
        before = self.runtime.ledger.path.read_bytes()
        for limit in (16, 17, 18, 19, 20):
            with self.subTest(limit=limit):
                self.policy["limits"]["model_calls"] = limit
                room = capacity(self.runtime.state, budget, self.work)
                self.assertGreaterEqual(room.optional_calls, 1)
                self.assertGreaterEqual(room.optional_tokens, self.work[0][1])
                self.assertGreaterEqual(room.protected_calls, 3)
                self.assertLessEqual(room.protected_calls + 1 + len(self.work) + 8, limit)
        with patch.dict(self.policy["project_workflow"]):
            del self.policy["project_workflow"]["coordinated_review"]
            self.assertEqual(capacity(self.runtime.state, budget, self.work).optional_calls, 0)
        self.assertEqual(self.runtime.ledger.path.read_bytes(), before)

    def test_no_reserve_borrowing_or_renewal_on_each_turn(self):
        budget = self.runtime.ledger.report()
        for change in (dict(context_rounds=1), dict(requested_files=["x.py"]),
                       dict(head="a different revision"), dict(repairs=1, context_rounds=1)):
            with self.subTest(change=change), patch.dict(self.task, change):
                room = capacity(self.runtime.state, budget, self.work)
                if not self.task["repairs"]:
                    self.assertEqual(room.optional_calls, 0)
                self.assertLessEqual(room.protected_calls + room.optional_calls, 8)
        self.policy["limits"]["model_calls"] = 15
        self.assertEqual(capacity(self.runtime.state, budget, self.work).optional_calls, 0)
        self.policy["limits"]["model_calls"] = 20
        self.policy["limits"]["tokens"]["limits"] = {"developer": 55000}
        budget["by_role"]["developer"] = dict(remaining=55000)
        self.assertLess(capacity(self.runtime.state, budget, self.work).optional_tokens, 28000)

    def probe(self, size=1589):
        old = {"store.py": blob("x" * 10000), "tests/read.py": blob("y" * 10000)}
        previous = context_checkpoint({}, revision="rev", phase="developer", summary="Prior finding",
                                      sources=old, requests={}, facts={})
        files = [*old, "handler.py#L50-L77"]
        sources = {**old, files[-1]: dict(content=("a\n" * 27 + "x" * (size - 54)),
                                         sha256="d"*64, excerpt=dict(start=50, end=77, total_lines=90))}
        self.task.update(context_rounds=3, requested_files=files,
                         context_activity=[dict(kind="need_context", direct_count=2, searches=1) for _ in range(3)],
                         search_results={"query": {"matches": [dict(path="handler.py", excerpt=files[-1])]}})
        return previous, sources

    def test_three_developer_lookups_then_a_small_hit_is_a_decision_not_a_fifth_lookup(self):
        previous, sources = self.probe()
        def decide():
            request = dict(phase="developer", goal=self.runtime.state["goal"], task={}, memory=previous,
                           retrieval=dict(context_followups_remaining=2, editable_regions=[dict(
                               path="app.py", whole_file=True, new_file=False, content="x")],
                               codex_profile=PROJECT_PROFILE), sources=deepcopy(sources))
            protect_delivery(self.runtime.engine, request, previous)
            return request

        with patch("agent_runtime.project_handoff.shared_sources", return_value={}):
            before = self.runtime.ledger.path.read_bytes()
            final = decide()
            self.assertEqual(final["retrieval"]["lookup_limit"], "overlap")
            self.assertEqual(final["retrieval"]["context_followups_remaining"], 0)
            choices = response_schema(final)["properties"]["verdict"]["enum"]
            self.assertNotIn("need_context", choices)
            self.assertIn("blocked", choices)
            self.assertEqual(final["sources"], sources)
            self.runtime.state["pending"] = {"request": {"payload": deepcopy(final)}, "kind": "model"}
            with patch.object(self.runtime.ledger, "report", side_effect=AssertionError("repriced")):
                self.assertEqual(final, decide())
            self.assertEqual(self.runtime.ledger.path.read_bytes(), before)

    def test_even_one_new_direct_line_or_incomplete_search_preserves_investigation(self):
        for fault in ("changed", "truncated", "missing", "partial", "search", "facts", "early", "large"):
            with self.subTest(fault=fault):
                previous, sources = self.probe(size=2200 if fault == "large" else 1589)
                if fault == "changed":
                    sources["store.py"] = blob("x" * 10000 + "\nnew\n")
                if fault == "truncated":
                    previous["sources"]["store.py"]["truncated"] = True
                if fault == "partial":
                    sources["store.py"]["truncated"] = True
                if fault == "missing":
                    del sources["store.py"]
                if fault == "search":
                    self.task["search_results"]["query"]["matches"].append(dict(excerpt="b.py#L1-L5"))
                if fault == "early":
                    self.task["context_activity"].pop()
                if fault == "facts":
                    self.task["context_activity"][-1]["facts"] = 1
                self.assertFalse(converged(self.task, previous, sources))

    def test_compact_checkpoint_is_provider_only_and_preserves_every_delivered_line(self):
        previous, sources = self.probe()
        previous["sources"]["x.py"] = dict(binary=True)
        previous["sources"]["y.py"] = dict(truncated=True, observed_sha256="b"*64)
        raw = dict(phase="developer", sources=sources, retrieval=dict(codex_profile=PROJECT_PROFILE),
                   task={}, memory=previous)
        before = deepcopy(raw)
        request = provider_request(raw)
        reduced = provider_request(dict(raw, retrieval=dict(raw["retrieval"], memory_index="v1")))
        self.assertLess(len(canonical(reduced)), len(canonical(request)))
        self.assertEqual(reduced["input"]["sources"], sources)
        self.assertEqual(reduced["output_schema"], request["output_schema"])
        memory = reduced["input"]["memory"]
        self.assertEqual(memory["entries"][0]["summary"], "Prior finding")
        self.assertEqual(memory["prior_sources"]["x.py"], "binary")
        self.assertEqual(memory["prior_sources"]["y.py"], "truncated")
        self.assertEqual(before, raw)
        raw["retrieval"] = {"memory_index": "v1"}
        self.assertEqual(provider_request(raw)["input"]["memory"], previous)


class LookupCosts(TestCase):
    def test_chief_can_compare_only_affordable_routes_and_replay_without_repricing(self):
        trial = delivery.AutonomousDelivery()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        engine = trial.runtime.engine
        trial.policy["project_workflow"]["coordinated_review"] = "v1"
        self.assertTrue(chief.request(engine, "reviewer", "Missing evidence"))
        raw = chief._payload(engine)
        chief._admit(engine, raw)
        original = deepcopy(raw)
        chief._compare_returns(engine, raw)
        quotes = raw["retrieval"]["return_estimates"]
        self.assertEqual(quotes.keys(), {"fix", "replan"})
        self.assertGreater(quotes["replan"]["tokens"], quotes["fix"]["tokens"])
        self.assertGreater(quotes["replan"]["calls"], quotes["fix"]["calls"])
        self.assertEqual(response_schema(raw), response_schema(original))
        ledger = trial.runtime.ledger
        self.assertEqual(ledger.report()["reserved"], 0)
        with patch.object(ledger, "report", return_value=dict(ledger.report(), remaining=1)):
            cheap = deepcopy(original)
            chief._compare_returns(engine, cheap)
            self.assertEqual(cheap, original)
        engine.state["pending"] = dict(kind="model", request=dict(payload=deepcopy(raw)))
        with patch.object(ledger, "report", side_effect=AssertionError("repriced")):
            replay = chief._payload(engine)
            chief._compare_returns(engine, replay)
            self.assertEqual(replay, raw)
            engine.state["pending"]["request"]["payload"]["retrieval"]["return_estimates"]["approve"] = {}
            with self.assertRaises(Closed):
                chief._compare_returns(engine, chief._payload(engine))

    def test_read_only_efficiency_summary_counts_only_complete_reported_tokens(self):
        trial = reports.ContextReportTests()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        trial.call({}, usage=dict(input_tokens=15, output_tokens=5, cached_input_tokens=12))
        trial.call({}, turn=1, verdict="blocked", usage=dict(input_tokens=72, output_tokens=8),
                   retrieval=dict(lookup_limit="overlap", context_followups_remaining=0))
        summary = trial.invoke("--summary")
        self.assertIn("Lookup share of reported tokens 20.0%", summary)
        self.assertIn("prepared 1 | ready 0 | blocked 1", summary)
        trial.call({}, turn=2, verdict="ready", usage=dict(input_tokens=1))
        self.assertNotIn("Lookup share", trial.invoke("--summary"))
