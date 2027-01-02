"""Reproduce the 367e lookup with a full reviewer input and four omitted dependencies."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from agent_runtime.project_context import protect_delivery, read_sources
from agent_runtime.project_context_report import _sources
from agent_runtime.project_requested import recover_reads
from agent_runtime.project_windows import supplied
from agent_runtime.reasoning import provider_request
from agent_runtime.token_budget import TokenBudget
import test_project_autonomous as delivery
import test_project_dependency_windows as fixtures


class RequestedReads(TestCase):
    def setUp(self):
        suite = fixtures.Dependencies()
        self.addCleanup(suite.doCleanups)
        suite.setUp()
        self.suite = suite
        self.repo, self.engine, self.task = suite.repo, suite.engine, suite.task
        self.head = self.task["head"]
        padding = "# filler\r\n" * 250
        more = {
            "pkg/processing.py": "def dispatch(queue):\r\n    return queue.get_message()\r\n",
            "pkg/encoding.py": "def encode_value(value):\r\n    return 'příjem' + value\r\n" + padding,
            "tests/test_work.py": padding + "def test_backlog():\r\n    assert True\r\n",
            "tests/test_pending.py": padding + "def test_submit():\r\n    assert True\r\n",
            "app.py": "def handle(q):\r\n    return encode_value(dispatch(q))\r\n",
        }
        for path, data in more.items():
            (suite.product / path).write_bytes(data.encode())
        self.repo.command("add", ".")
        self.repo.command("commit", "-qm", "Read-only dependencies")
        self.head = self.task["head"] = self.repo.resolve("main")
        self.requests = [suite.api, suite.storage, "pkg/processing.py", "pkg/encoding.py",
                         "tests/test_work.py", "tests/test_pending.py"]
        self.task.update(context_rounds=1, requested_files=self.requests)
        required = ["app.py", suite.reserved]
        baseline = self.repo.context(self.head, [*required, suite.api, "pkg/processing.py"], 100000)
        self.fixed = sum(len(v["content"].encode()) for v in baseline.values())
        self.policy = suite.policy
        self.policy["limits"].update(context_files=len(self.requests) + 2, context_bytes=self.fixed + 500)
        rows, omitted = read_sources(self.repo, self.head, [*required, *self.requests], [],
                                     self.policy["limits"]["context_bytes"])
        self.view = dict(phase="reviewer", sources=rows, omitted_paths=omitted,
                         retrieval=dict(context_followups_remaining=2), task={})
        self.assertEqual(len(_sources(self.view)["omitted"]), 4)

    def test_six_requested_four_omitted_get_only_exact_ranges_and_keep_frozen_sources(self):
        expected = [self.suite.storage + "#L4-L5", "pkg/encoding.py#L1-L2",
                    "tests/test_work.py#L251-L252", "tests/test_pending.py#L251-L252"]
        immutable = deepcopy(self.view)
        (self.suite.product / self.suite.storage).write_text("raise AssertionError('dirty worktree')")
        for phase in ("reviewer", "architect", "architect_accept"):
            view = dict(self.view, phase=phase)
            recover_reads(self.engine, view, lambda q, v: True)
            details = _sources(view)
            self.assertEqual(details["excerpts"], expected)
            self.assertEqual(details["omitted"], _sources(immutable)["omitted"])
            self.assertEqual(details["full"], _sources(immutable)["full"])
            self.assertEqual(view["sources"], self.repo.context(self.head, view["sources"], 100000))
            for path in details["omitted"]:
                self.assertFalse(supplied(path, view["sources"]))
            self.assertLessEqual(details["source_bytes"], self.fixed + 500)
            self.assertEqual(len(view["sources"]), self.policy["limits"]["context_files"])
            self.assertEqual(view["sources"][self.suite.reserved], immutable["sources"][self.suite.reserved])
        self.assertEqual(self.view, immutable)

    def test_only_requested_dependencies_and_existing_spare_bytes_are_used(self):
        selected = self.suite.storage
        self.task["requested_files"] = [selected]
        original = deepcopy(self.view)
        for obj, change in (
                (self.policy, dict(critical_paths=[selected])), (self.policy, dict(protected_paths=["pkg/**"])),
                (self.policy, dict(allowed_paths=["pkg/**"])), (self.policy, dict(test_paths=[selected])),
                (self.task, dict(context=[selected])), (self.task, dict(risk="high")),
                (self.task, dict(requested_files=[selected + "#L1-L20"])),
                (self.view, dict(phase="tester")), (self.view, dict(phase="developer")),
                (self.policy["limits"], dict(context_bytes=self.fixed))):
            with self.subTest(change=change), patch.dict(obj, change), patch.object(
                    self.repo, "context", side_effect=AssertionError):
                recover_reads(self.engine, self.view, lambda q, v: True)
        self.assertEqual(self.view, original)
        with patch.object(self.repo, "context", return_value={selected: dict(content="bad", sha256="stale")}):
            recover_reads(self.engine, self.view, lambda q, v: True)
        self.assertEqual(self.view, original)
        with patch.dict(self.policy["limits"], context_bytes=self.fixed + 10):
            recover_reads(self.engine, self.view, lambda q, v: True)
        self.assertEqual(self.view, original)
        # Reclaim only a marker slot. A dropped path with no slot cannot evict other material.
        self.view["omitted_paths"] = [selected]
        del self.view["sources"][selected]
        with patch.dict(self.policy["limits"], context_files=len(self.view["sources"])):
            before = deepcopy(self.view)
            recover_reads(self.engine, self.view, lambda q, v: True)
            self.assertEqual(before, self.view)

    def test_overlap_whole_file_recovery_and_serialization_budget(self):
        path = self.suite.storage
        self.task["requested_files"] = [path]
        self.policy["limits"]["context_files"] += 1
        self.view["sources"].update(self.repo.context(self.head, [path + "#L1-L4"], 1000))
        recover_reads(self.engine, self.view, lambda q, v: True)
        self.assertEqual(_sources(self.view)["excerpts"], [path + "#L1-L4", path + "#L5-L5"])
        self.assertIn(path, self.view["omitted_paths"])
        self.assertTrue(supplied(path + "#L1-L5", self.view["sources"]))
        self.assertFalse(supplied(path, self.view["sources"]))
        path = self.suite.api
        self.task["requested_files"] = [path]
        self.view["sources"][path] = dict(omitted=True, bytes=100)
        self.view["task"]["large"] = "x" * 205000
        recover_reads(self.engine, self.view, lambda q, v: True)
        self.assertTrue(self.view["sources"][path]["omitted"])
        self.view["task"].clear()
        recover_reads(self.engine, self.view, lambda q, v: True)
        self.assertEqual(self.view["sources"][path], self.repo.context(self.head, [path], 1000)[path])
        self.assertTrue(supplied(path, self.view["sources"]))

    def test_owner_api_beats_incidental_calls_and_total_optional_cap_binds(self):
        paths = [f"pkg/queue_{i}.py" for i in range(5)]
        for path in paths:
            (self.suite.product / path).write_text(
                "def dispatch():\n    return None\n\ndef get_message():\n" +
                "    # read data\n" * 100 + "    return {}\n" + "# unrelated\n" * 600)
        self.repo.command("add", ".")
        self.repo.command("commit", "-qm", "Larger dependencies")
        self.task.update(requested_files=paths, head=self.repo.resolve("main"))
        self.policy["limits"].update(context_bytes=7000)
        rows, omitted = read_sources(self.repo, self.task["head"], ["app.py", self.suite.api, *paths], [], 7000)
        self.view.update(sources=rows, omitted_paths=omitted)
        fixed = _sources(self.view)["source_bytes"]
        recover_reads(self.engine, self.view, lambda q, v: True)
        observed = _sources(self.view)
        # Three owner API declarations fit. Two smaller called helpers
        # can use the residual space but never another 1.6k declaration.
        self.assertEqual(observed["excerpts"], [p + "#L4-L105" for p in paths[:3]] +
                         [p + "#L1-L2" for p in paths[3:]])
        self.assertEqual(set(observed["omitted"]), set(paths))
        self.assertLessEqual(observed["source_bytes"] - fixed, 6000)

    def test_real_ledger_prices_each_exposure_and_replays_accepted_rows_without_repricing(self):
        case = delivery.AutonomousDelivery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        engine, task, policy = case.runtime.engine, case.task, case.policy
        engine.repo = self.repo
        task.update(head=self.head, context_rounds=1, requested_files=self.requests)
        policy.update(allowed_paths=self.suite.allowed, protected_paths=[])
        policy["project_workflow"]["coordinated_review"] = "v1"
        policy["limits"].update(context_bytes=self.fixed + 500, context_files=8)
        self.view.update(goal=engine.goal)
        self.view["retrieval"]["context_followups_remaining"] = 0

        def build():
            out = deepcopy(self.view)
            protect_delivery(engine, out, {})
            return out

        original = deepcopy(self.view)
        quoted = build()
        self.assertEqual(len(_sources(quoted)["excerpts"]), 4)
        self.assertEqual(case.runtime.ledger.report()["reserved"], 0)
        with patch.dict(task, requested_files=[]):
            legacy = build()
        costs = [case.runtime.ledger.estimate(provider_request(dict(p, effect_id="0" * 64)))
                 for p in (legacy, quoted)]
        self.assertGreater(costs[1], costs[0])
        settings = policy["limits"]["tokens"]
        settings["limits"] = {"reviewer": costs[1] - 1}
        engine.store.token_budget = TokenBudget(case.runtime.fixture.floor.home / "limited", **settings)
        limited = build()
        self.assertGreater(len(_sources(limited)["excerpts"]), 0)
        self.assertLess(len(_sources(limited)["excerpts"]), 4)
        for prior in (quoted, limited, legacy):
            with patch.dict(engine.state, pending=dict(kind="model", request=dict(payload=prior))), patch.object(
                    engine.store.token_budget, "report", side_effect=AssertionError):
                self.assertEqual(build(), prior)
        self.assertEqual(self.view, original)
