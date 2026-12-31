"""Reproduce overlapping developer reads with Git, durable state and a local model peer."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from control_plane_core import context_checkpoint

from agent_runtime.contracts import response_schema
from agent_runtime.controller import Controller
from agent_runtime.git import GitRepository
from agent_runtime.io import canonical
from agent_runtime.project_context import lookup_stalled
from agent_runtime.project_handoff import _verified
from agent_runtime.project_navigation import named_dependency
from agent_runtime.project_windows import complementary_excerpt, developer_window, supplied, synthesis_ready
from agent_runtime.store import Store
import test_architect_delivery as planning
import test_project_context as fixtures


class DeveloperWindows(TestCase):
    def setUp(self):
        plan = self.plan = planning.PlannerDelivery()
        self.addCleanup(plan.doCleanups)
        plan.setUp()
        plan.reads = plan.reads[:1]
        self.assertEqual(plan.advance()["phase"], "architect")
        self.assertEqual(plan.advance()["phase"], "test_design")
        self.calls = []
        self.reads = [
            [planning.STORE + "#L95-L268", planning.PROJECT + "#L1-L206",
             planning.VIEW + "#L1-L100", planning.CLI + "#L1-L100"],
            [planning.CLI + "#L260-L294", planning.STORE + "#L220-L290", planning.VIEW + "#L130-L190"],
            [planning.REPORT + "#L23-L100", planning.STORE + "#L38-L170",
             planning.VIEW + "#L1-L16", planning.VIEW + "#L38-L85",
             planning.PROJECT + "#L194-L206", "app.py#L1-L100"]]
        self.assertEqual(self.advance()["phase"], "developer")

    def advance(self):
        self.engine = Controller(self.plan.root, reasoning=self)
        return self.engine.tick()

    def execute(self, payload):
        output = dict(summary="Inspect the requested dependencies", verdict="ready", risk="medium", findings=[],
                      acceptance_evidence=[], requested_files=[], requested_searches=[], requested_facts=[])
        if payload["phase"] == "test_design":
            output.update(data_boundary="stored", scenarios=[dict(criterion_id="AC-1", description="Check reports")])
        else:
            self.assertEqual(payload["phase"], "developer")
            i = len(self.calls)
            self.calls.append(deepcopy(payload))
            output.update(replacements=[])
            if i < len(self.reads):
                output.update(verdict="need_context", requested_files=self.reads[i])
            else:
                region = next(r for r in payload["retrieval"]["editable_regions"] if r["path"] == planning.VIEW)
                output.update(replacements=[dict(id=region["id"], delete_file=False,
                                                 content=region["content"] + "# changed\n")])
        return dict(result=output, usage=dict(input_tokens=18500, output_tokens=150))

    def test_final_combination_keeps_the_new_dependency_then_replays_without_a_fifth_call(self):
        for _ in self.reads:
            self.assertEqual(self.advance()["phase"], "developer")
        first, second, third = self.calls
        # The owner named usage_report, but its source module is report.py.
        # The second dependency is an observed contract excerpt, never a fixture.
        self.assertEqual(first["sources"][planning.REPORT]["content"], self.plan.files[planning.REPORT])
        for payload in self.calls:
            self.plan.assert_sources(payload)
            self.assertNotIn("synthesis_turn", payload["retrieval"])
            self.assertEqual(payload["retrieval"]["editable_regions"], first["retrieval"]["editable_regions"])
            self.assertFalse(any(path.startswith("tests/") for path in payload["sources"]))
        self.assertEqual(third["sources"][planning.REPORT], first["sources"][planning.REPORT])
        self.assertTrue(supplied(planning.STORE + "#L1-L94", third["sources"]))
        self.assertTrue(all(supplied(q, second["sources"]) for q in self.reads[0]))
        self.assertTrue(all(supplied(q, third["sources"]) for q in self.reads[1]))

        # Interrupt after the final model reply but before the task records it.
        engine = Controller(self.plan.root, reasoning=self)
        (self.plan.case.product / planning.REPORT).write_text("dirty worktree\n")
        with patch.object(engine.store, "after_receipt", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.tick()
        pending = Store(self.plan.root).state["pending"]
        final = pending["request"]["payload"]
        self.assertTrue(final["retrieval"]["synthesis_turn"])
        self.assertNotIn("stalled", final["retrieval"])
        self.assertEqual(final["retrieval"]["context_followups_remaining"], 0)
        self.assertNotIn("need_context", response_schema(final)["properties"]["verdict"]["enum"])
        self.assertTrue(all(supplied(q, final["sources"]) for q in self.reads[-1]))
        self.assertNotIn(b"dirty worktree", canonical(final))
        self.assertEqual(self.advance()["phase"], "apply_developer")
        self.assertIn(pending["id"], self.engine.state["receipts"])
        self.assertEqual(len(self.calls), 4)

    def test_focused_tester_can_resolve_the_owner_api_without_restoring_the_unrelated_source(self):
        self.reads = []
        for phase in ("apply_developer", "verify", "tester"):
            result = self.advance()
            self.assertEqual(result["phase"], phase, result)
        engine = Controller(self.plan.root, reasoning=self)
        with patch.object(engine, "dispatch_model", side_effect=KeyboardInterrupt) as dispatch, \
                self.assertRaises(KeyboardInterrupt):
            engine.tick()
        payload, = dispatch.call_args.args
        visible = payload["sources"]
        self.assertIn(planning.VIEW, payload["retrieval"]["change_review"]["focused_files"])
        self.assertNotIn(planning.VIEW, visible)
        self.assertNotIn("def unrelated", "".join(row["content"] for key, row in visible.items()
                                                   if key.startswith(planning.VIEW + "#L")))
        module = planning.REPORT
        self.assertEqual(visible[module]["content"], self.plan.files[module])
        original = engine.repo.context(engine.task["head"], [planning.VIEW], 100000)
        with patch.object(engine.repo, "context", side_effect=AssertionError("duplicate or stale import")):
            self.assertEqual(named_dependency(engine, payload, import_sources=original), {})
            view = {q: r for q, r in visible.items() if q != module}
            original[planning.VIEW]["content"] += "# mismatch\n"
            self.assertEqual(named_dependency(engine, dict(payload, sources=view), import_sources=original), {})


class LookupProgress(TestCase):
    def setUp(self):
        case = fixtures.ProjectContextTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.product = case.product
        self.repo = GitRepository(case.product, "main")

    def commit(self, files):
        for path, text in files.items():
            (self.product / path).write_bytes(text.encode())
        self.repo.command("add", ".")
        self.repo.command("commit", "-qm", "Evidence")
        return self.repo.resolve("main")

    def observed(self, head, queries):
        return context_checkpoint({}, revision=head, phase="developer", summary="Prior reads",
                                  sources=self.repo.context(head, queries, 100000), requests={}, facts={})

    def test_api_after_a_long_prefix_is_anchored_to_the_original_observation(self):
        body = "# explanation\n" * 650 + "def summarize_events():\n    return 17\n"
        head = self.commit({"api.py": body})
        observed = self.observed(head, ["api.py"])["sources"]["api.py"]
        goal = "Use summarize_events"
        name, row = _verified(self.repo, head, "api.py", observed, objective=goal)
        self.assertEqual(name, "api.py#L651-L652")
        self.assertEqual(row, self.repo.context(head, [name], 6000)[name])
        self.assertIn("return 17", row["content"])
        self.assertNotIn("return 17", _verified(self.repo, head, "api.py", observed)[1]["content"])
        with patch.dict(observed, observed_sha256="changed"):
            self.assertIsNone(_verified(self.repo, head, "api.py", observed, objective=goal))

    def test_short_search_hit_does_not_displace_the_owner_named_operation(self):
        body = "# comments\n" * 25 + "def summarize_events():\n    return 17\n"
        head = self.commit({"api.py": body})
        row = self.repo.context(head, ["api.py"], 6000)["api.py"]
        sources = self.repo.context(head, ["api.py#L17-L22"], 6000)
        self.assertIsNone(complementary_excerpt("api.py", row, sources))
        name, part = complementary_excerpt("api.py", row, sources, objective="Call summarize_events")
        self.assertEqual(name, "api.py#L23-L27")
        self.assertEqual(part, self.repo.context(head, [name], 6000)[name])

    def test_older_and_higher_risk_workflows_keep_the_original_allowance(self):
        policy = dict(project_workflow=dict(autonomous_repair="v1"))
        task = dict(risk="medium")
        self.assertTrue(developer_window(policy, task, "developer"))
        self.assertFalse(developer_window({}, task, "developer"))
        self.assertFalse(developer_window(policy, task, "reviewer"))
        for change in (dict(risk="high"), dict(critical=True), dict(candidate_critical_paths=["x"]),
                       dict(repairs=1), dict(revision_hunks=["pinned"])):
            self.assertFalse(developer_window(policy, {**task, **change}, "developer"))

    def test_two_new_bytes_in_merged_windows_are_separators_only_in_the_correct_lexical_context(self):
        path = "actions.py"
        query = path + "#L18-L77"
        for start, finish, gap, stalled in [
                ("", "", "\n\n", True), ("", "", "\r\n\r\n", True),
                ("text = '''\n", "'''\n", "\n\n", False),
                ("text = f'''\n", "'''\n", "\n\n", False),
                ("", "", "\npass\n", False)]:
            with self.subTest(gap=gap, start=start):
                body = start + "# body\n" * 47 + gap + "# tail\n" * 45 + finish
                if start:
                    body = body.replace("# body\n", "", 1)
                head = self.commit({path: body})
                task = dict(head=head, requested_files=[query], context_activity=[dict(kind="need_context")])
                previous = self.observed(head, [path + "#L18-L47", path + "#L50-L77"])
                sources = self.repo.context(head, [query], 100000)
                self.assertFalse(lookup_stalled(task, previous, sources, economy=True))
                self.assertEqual(lookup_stalled(task, previous, sources, economy=True, repo=self.repo), stalled)
                self.assertTrue(supplied(query, sources))
                task.update(search_results={"term": {"matches": [{"path": "unopened.py"}]}})
                self.assertFalse(lookup_stalled(task, previous, sources, economy=True, repo=self.repo))

    def test_incomplete_or_substantial_new_reads_and_searches_keep_normal_lookups(self):
        old = ["one.py", "two.py"]
        head = self.commit({**{q: "# line\n" * 290 for q in old}, "small.py": "# code\n" * 10,
                            "large.py": "# code\n" * 300})
        previous = self.observed(head, old)
        for new, allowed in [("small.py", True), ("small.py#L1-L100", True),
                             ("small.py#L1-L9", False), ("missing.py", False), ("large.py", False)]:
            requests = [*old, new]
            task = dict(head=head, requested_files=requests, context_activity=[dict(kind="need_context")] * 2)
            sources = self.repo.context(head, requests, 100000)
            self.assertEqual(synthesis_ready(task, previous, sources), allowed)
            task["context_activity"][-1] = dict(kind="need_context", searches=1)
            self.assertFalse(synthesis_ready(task, previous, sources))

        # A small delta in a partially observed file can be a new operation.
        previous = self.observed(head, [*old, "small.py#L1-L9"])
        requests = [*old, "small.py"]
        task = dict(head=head, requested_files=requests, context_activity=[dict(kind="need_context")] * 2)
        self.assertFalse(synthesis_ready(task, previous, self.repo.context(head, requests, 100000)))
