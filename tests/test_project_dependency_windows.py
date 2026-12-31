"""Role-local source delivery across immutable Git reads and narrow test selection."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from control_plane_core import context_checkpoint

from agent_runtime.context import context_revision
from agent_runtime.git import GitRepository
from agent_runtime.io import canonical
from agent_runtime.project_context import read_sources
from agent_runtime.project_edits import editable_regions, region_sources
from agent_runtime.project_handoff import quality_handoff, shared_sources
from agent_runtime.project_test_sources import planning_test_paths
from agent_runtime.project_windows import supplied
from agent_runtime.prompts import PROJECT_PROFILE, codex_request
from agent_runtime.reasoning import provider_request
from agent_runtime.unittest_runner import command
import test_project_context as fixtures


class Dependencies(unittest.TestCase):
    def setUp(self):
        case = fixtures.ProjectContextTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.product = case.product
        self.repo = GitRepository(self.product, "main")
        self.fixture = "tests/test_provider_backlog.py"
        self.reserved = "tests/test_independent_backlog.py"
        self.blocked = "tests/test_private_backlog.py"
        self.allowed = ["pkg/command.py", "pkg/selection.py"]
        self.api = "pkg/statistics.py"
        self.storage = "pkg/records.py"
        padding = "    # Unrelated implementation detail\n" * 190
        self.files = {
            self.api: "def summarize_queue(store):\n    row = store.get_message()\n"
                      "    return row['submitted'], row.get('processed')\n",
            self.storage: "class Queue:\n    def __init__(self):\n        self.items = {}\n"
                          "    def get_message(self):\n        return self.items\n"
                          "    def unrelated(self):\n" + padding +
                          "        pass\n    def submit(self):\n        self.items['submitted'] = 1\n"
                          "        self.items['processed'] = 0\n",
            self.allowed[0]: "from .statistics import summarize_queue\n"
                             "def execute(queue):\n    return summarize_queue(queue)\n\n"
                             "def unrelated():\n" + padding + "    pass\n\n"
                             "def main(queue):\n    try:\n        execute(queue)\n"
                             "    except LookupError:\n        return 2\n",
            self.allowed[1]: "from .records import Queue\n"
                             "def _load():\n    return Queue()\n\n"
                             "def unrelated():\n" + padding + "    pass\n\n"
                             "def select():\n    return _load()\n",
            self.fixture: "raise AssertionError('Do not import')\n# Existing example\n",
            self.reserved: "# Never share independent evidence\n",
            self.blocked: "# Protected\n",
            "tests/not_a_package/test_other_backlog.py": "# Not discoverable\n",
        }
        for path, text in self.files.items():
            dest = self.product / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(text.replace("\n", "\r\n").encode())
        self.repo.command("add", ".")
        self.repo.command("commit", "-qm", "Scoped queue module")
        head = self.repo.resolve("main")
        policy = self.policy = case.config
        policy.update(test_paths=[self.reserved], protected_paths=[self.blocked], allowed_paths=self.allowed,
                      project_workflow=dict(quality_control="v2", delivery_economy="v1",
                                            autonomous_repair="v1", coordinated_review="v1"),
                      reasoning=dict(kind="codex"))
        policy["execution"]["commands"] = [command("tests", "results.xml", ["test_base.py"])]
        policy["limits"].update(context_files=24, context_bytes=100000)
        spans = [dict(path=p, start=i, end=i+1) for p, line in zip(self.allowed, ("def execute", "def select"))
                 for i, value in enumerate(self.files[p].splitlines()) if line in value]
        plan = dict(head=head, base=head, spec_hash="plan", verdict="ready", summary="Private design")
        self.task = dict(head=head, base=head, spec_hash="plan", risk="medium", working_set=self.allowed,
                         edit_regions=dict(spans=spans), role_results=dict(architect=plan), memory={})
        self.engine = SimpleNamespace(policy=policy, task=self.task, repo=self.repo, state=dict(policy_hash="scope"),
                                      goal=dict(objective="Show --backlog with summarize_queue"))
        rows = self.repo.context(head, self.files, 100000)
        self.record("architect", rows)
        self.record("tester", rows)

    def record(self, role, sources):
        self.task["memory"][role] = context_checkpoint(self.task["memory"].get(role, {}),
            revision=context_revision(self.task, "scope"), phase=role,
            summary="Private " + role, sources=sources, requests={}, facts={})

    def view(self, requests=()):
        task = self.task
        task.update(requested_files=list(requests), context_rounds=int(bool(requests)))
        spans = task["edit_regions"]["spans"]
        regions = editable_regions(self.repo, task, spans, 100000)
        rows, omitted = read_sources(self.repo, task["head"], [*requests, *region_sources(spans)], [], 100000)
        payload = dict(phase="developer", sources=rows, omitted_paths=omitted,
                       retrieval=dict(editable_regions=regions, codex_profile=PROJECT_PROFILE,
                                      edit_protocol="regions/v1", context_followups_remaining=4))
        quality_handoff(self.engine, payload)
        rows.update(shared_sources(self.engine, payload))
        self.assertEqual(rows, self.repo.context(task["head"], rows, 100000))
        return payload

    def test_api_producer_helpers_and_error_boundary_survive_an_unrelated_lookup(self):
        previous = deepcopy(self.task["memory"])
        with patch.dict(self.policy["project_workflow"]):
            self.policy["project_workflow"].pop("coordinated_review")
            original = self.view()
        self.assertNotIn("existing_test_paths", original["retrieval"])
        self.assertNotIn(b"def submit", canonical(original))
        initial = self.view()
        self.assertEqual(previous, self.task["memory"])
        self.assertEqual(initial["retrieval"]["editable_regions"], original["retrieval"]["editable_regions"])
        self.assertFalse(any(q.startswith("tests/") for q in initial["sources"]))
        self.record("developer", initial["sources"])
        (self.product / self.storage).write_text("dirty worktree\n")
        # A new session gets the requested example and verified implementations
        # without an extra full read of the source modules.
        focused = self.view([self.fixture])
        self.assertIn(self.fixture, focused["sources"])
        for payload in (initial, focused):
            visible = canonical(payload)
            for name in (b"def summarize_queue", b"def get_message", b"def submit", b"def _load", b"def main"):
                self.assertIn(name, visible)
            for bad in (b"Never share", b"Private architect", b"Private tester", b"dirty worktree"):
                self.assertNotIn(bad, visible)
            self.assertEqual(payload["retrieval"]["existing_test_paths"], ["tests/test_base.py", self.fixture])
        self.assertEqual(focused, self.view([self.fixture]))
        # Compare actual serialized provider inputs for the same two turns.
        def size(payload):
            return len(codex_request(provider_request(payload)))

        with patch.dict(self.policy["project_workflow"]):
            self.policy["project_workflow"].pop("coordinated_review")
            self.task["memory"].pop("developer")
            self.record("developer", original["sources"])
            same_request = self.view([self.fixture])
            wide = self.view([*self.allowed, self.storage, self.fixture])
        self.assertNotIn(b"def submit", canonical(same_request))
        self.assertLess(size(initial) + size(focused), 0.65 * (size(original) + size(same_request)))
        for operation in (b"def submit", b"def _load", b"def main", b"Existing example"):
            self.assertIn(operation, canonical(wide))
            self.assertIn(operation, canonical(focused))
        self.assertLess(size(initial) + size(focused), 0.65 * (size(original) + size(wide)))

    def test_explicit_ranges_win_and_complementary_sources_are_never_counted_twice(self):
        initial = self.view()
        self.record("developer", initial["sources"])
        selectors = [self.storage + "#L1-L2", self.storage + "#L4-L6", self.allowed[1] + "#L1-L2"]
        result = self.view(selectors)
        self.assertTrue(all(supplied(q, result["sources"]) for q in selectors))
        covered = set()
        for q, row in result["sources"].items():
            if part := row.get("excerpt"):
                lines = {(q.rsplit("#L", 1)[0], i) for i in range(part["start"], part["end"] + 1)}
                self.assertFalse(lines & covered)
                covered.update(lines)
        with patch.dict(self.policy["limits"], context_files=len(selectors) + 2):
            small = self.view(selectors)
            self.assertEqual(len(small["sources"]), len(selectors) + 2)
            self.assertTrue(all(supplied(q, small["sources"]) for q in selectors))
        with patch.dict(self.policy["limits"], context_bytes=1500):
            limited = self.view(selectors)
            rows = [*limited["retrieval"]["editable_regions"], *limited["sources"].values()]
            self.assertLessEqual(sum(len(row["content"].encode()) for row in rows), 1500)

    def test_observations_are_bound_to_this_role_revision_and_actual_excerpt(self):
        initial = self.view()
        self.record("developer", initial["sources"])
        prior = self.task["memory"]["developer"]
        selector = next(q for q, row in initial["sources"].items() if "def submit" in row["content"])
        for change in (dict(observed_sha256="wrong"), dict(sha256="wrong"), dict(observed_bytes=1),
                       dict(excerpt=dict(start=2, end=3, total_lines=8))):
            with patch.dict(prior["sources"][selector], change):
                self.assertNotIn(b"def submit", canonical(self.view([self.fixture])))
        with patch.dict(prior, revision="stale"):
            self.assertNotIn(b"def summarize_queue", canonical(self.view([self.fixture])))
        with patch.dict(self.task, repairs=1):
            self.assertNotIn(b"def submit", canonical(self.view()))
        with patch.dict(self.task, critical=True):
            self.assertNotIn(b"def submit", canonical(self.view()))

    def test_partial_plan_cannot_authorize_unobserved_methods_or_sibling_tests(self):
        memory = self.task["memory"]
        memory.pop("architect")
        observed = [*self.allowed, self.api, self.storage + "#L1-L156"]
        self.record("architect", self.repo.context(self.task["head"], observed, 100000))
        payload = self.view()
        self.assertIn(b"def get_message", canonical(payload))
        self.assertNotIn(b"def submit", canonical(payload))
        self.assertFalse(any(q.startswith("tests/") for q in payload["sources"]))
        with patch.dict(self.policy, protected_paths=[self.blocked, self.storage]):
            self.assertNotIn(b"def get_message", canonical(self.view()))

    def test_test_names_do_not_change_runner_selection_or_authorize_new_reads(self):
        tree = self.repo.tree(self.task["head"])
        policy = deepcopy(self.policy)
        names = planning_test_paths(tree, self.policy, self.engine.goal["objective"])
        self.assertEqual(self.policy, policy)
        self.assertEqual(names, ["tests/test_base.py", self.fixture])
        policy["execution"]["commands"][0][2] = "raise AssertionError()"
        self.assertEqual(planning_test_paths(tree, policy, self.engine.goal["objective"]), [])
