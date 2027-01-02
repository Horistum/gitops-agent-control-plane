"""Reproduce the repeated blind reviews and omitted range requests from f266."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from agent_runtime.io import canonical
from agent_runtime.project_context import protect_delivery, read_sources
from agent_runtime.project_requested import recover_reads
from agent_runtime.project_review_plan import lookup_decision
from agent_runtime.project_windows import supplied
from agent_runtime.prompts import PROJECT_PROFILE
from agent_runtime.reasoning import provider_request
import test_project_dependency_windows as fixtures
import test_project_incremental_review as increments
import test_project_requested as requested


class ReviewWindows(TestCase):
    def test_test_only_review_is_priced_and_reopened_without_reinflating_unchanged_files(self):
        trial = increments.IncrementalReview()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        trial.append(trial.view(), "c")
        first = trial.view()
        protect_delivery(trial.engine, first, {}, original_sources=trial.original)
        roles = [("reviewer", 34000), ("architect_accept", 30000)]
        budget = dict(trial.engine.store.token_budget.report(), remaining=120000)

        def quote(originals):
            return lookup_decision(trial.state, budget, roles, first, {}, original_sources=originals)

        self.assertEqual(quote(None), (None, "incomplete"))
        self.assertEqual(quote(trial.original), (0, "surplus"))
        # A digest on a surviving excerpt establishes provenance, not completeness.
        for key in [q for q in first["sources"] if q.startswith("app.py#L")]:
            with self.subTest(dropped=key), patch.dict(first["sources"]):
                del first["sources"][key]
                self.assertEqual(quote(trial.original), (None, "incomplete"))
            with self.subTest(truncated=key), patch.dict(first["sources"][key], truncated=True):
                self.assertEqual(quote(trial.original), (None, "incomplete"))
        test_part = next(key for key in first["sources"] if key.startswith(trial.fixture.primary + "#L"))
        for target, change in (
                (trial.task, dict(context=["app.py"])),
                (trial.task, dict(requested_files=["missing.py"])),
                (trial.original["app.py"], dict(sha256="stale")),
                (trial.task["acceptance"], dict(passed=False)),
                (first["retrieval"]["change_review"], dict(focused_ranges_hash="stale")),
                (first["sources"]["app.py#L1-L6"], dict(content="wrong")),
                (first["sources"][test_part], dict(truncated=True))):
            with self.subTest(change=change), patch.dict(target, change):
                self.assertEqual(quote(trial.original), (None, "incomplete"))

        trial.fixture.observe(first)
        trial.task.update(context_rounds=1, requested_files=["app.py#L1-L3"],
                          context_activity=[dict(kind="need_context", files=1, searches=0)])
        previous = trial.task["memory"]["reviewer"]
        raw = trial.view()

        def build():
            out = deepcopy(raw)
            protect_delivery(trial.engine, out, previous, original_sources=trial.original)
            return out

        reduced = build()
        self.assertTrue(supplied("app.py#L1-L3", reduced["sources"]))
        self.assertEqual(first["sources"], reduced["sources"])
        self.assertEqual(first["retrieval"]["independent_checks"], reduced["retrieval"]["independent_checks"])
        self.assertEqual(first["retrieval"]["change_review"]["modified_patch"],
                         reduced["retrieval"]["change_review"]["modified_patch"])
        self.assertNotIn("old opinion", str(reduced))
        sizes = [len(canonical(provider_request(p))) for p in (raw, reduced)]
        self.assertGreater(sizes[0] - sizes[1], 8000)
        with patch.dict(trial.state, pending=dict(kind="model", request=dict(payload=reduced))):
            self.assertEqual(build(), reduced)
        with patch("agent_runtime.project_focus.bind_review_windows"):
            legacy = build()
        self.assertNotIn("focused_ranges_hash", legacy["retrieval"]["change_review"])
        with patch.dict(trial.state, pending=dict(kind="model", request=dict(payload=legacy))):
            self.assertEqual(build(), legacy)
        for request in ("app.py", "app.py#L8-L25"):
            with patch.dict(trial.task, requested_files=[request]):
                self.assertEqual(build()["sources"]["app.py"], trial.original["app.py"])
        with patch.dict(previous["sources"]["app.py#L1-L6"], observed_sha256="wrong"):
            self.assertEqual(build()["sources"]["app.py"], trial.original["app.py"])

    def test_recover_a_requested_range_within_its_original_bounds_and_label_the_partial_read(self):
        case = requested.RequestedReads()
        self.addCleanup(case.doCleanups)
        case.setUp()
        path = case.suite.storage
        for start in (1, 5):
            query = f"{path}#L{start}-L200"
            case.task.update(requested_files=[query])
            rows, omitted = read_sources(case.repo, case.head, [case.suite.api, query], [], 500)
            self.assertTrue(rows[query].get("omitted"))
            view = dict(case.view, sources=rows, omitted_paths=omitted)
            recover_reads(case.engine, view, lambda q, v: True)
            self.assertFalse(supplied(query, view["sources"]))
            if start == 1:
                self.assertIn(path + "#L4-L5", view["sources"])
                self.assertIn(query, view["omitted_paths"])
            else:
                self.assertEqual(view["sources"], rows)

    def test_blind_reviews_get_reader_contracts_without_asking_for_full_dependencies(self):
        case = fixtures.Dependencies()
        self.addCleanup(case.doCleanups)
        case.setUp()
        (case.product / case.api).write_text(case.files[case.api].replace(
            "    row =", "    from .limits import Limits\n    Limits.load().report()\n    row ="))
        (case.product / "pkg/limits.py").write_text(
            "class Limits:\n    @classmethod\n    def load(cls):\n        return cls()\n"
            "    def report(self):\n        return 42\n    def unrelated(self):\n        return 99\n")
        case.repo.command("add", ".")
        case.repo.command("commit", "-qm", "Optional limits")
        head = case.repo.resolve("main")
        case.task.update(head=head, frozen_tests=dict(edits=[dict(path=case.reserved)]))
        paths = [*case.allowed, case.reserved, case.api]
        rows = case.repo.context(head, paths, 100000)
        (case.product / "pkg/limits.py").write_text("raise AssertionError('dirty worktree')")

        def build(role="reviewer", accept=True):
            out = dict(phase=role, sources=deepcopy(rows), retrieval=dict(codex_profile=PROJECT_PROFILE))
            recover_reads(case.engine, out, lambda q, v: accept)
            return out["sources"]

        expected = [*paths, case.storage + "#L4-L5", "pkg/limits.py#L2-L4", "pkg/limits.py#L5-L6"]
        for role in ("reviewer", "architect_accept"):
            self.assertEqual(build(role), case.repo.context(head, expected, 100000))
        self.assertEqual(build(accept=False), rows)
        self.assertEqual(build("tester"), rows)
        for target, change in ((case.policy, dict(critical_paths=["pkg/limits.py", case.storage])),
                               (case.policy["limits"], dict(context_files=len(rows))),
                               (case.task, dict(risk="high")), (case.task, dict(context_rounds=1))):
            with self.subTest(change=change), patch.dict(target, change):
                self.assertEqual(build(), rows)
