"""A final source correction can need both an imported API and its conditional reader."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent_runtime.git import GitRepository
from agent_runtime.io import canonical
from agent_runtime.project_context import protect_delivery
from agent_runtime.project_repair_sources import repair_sources
from runtime_support import build_product
import test_project_recovery_costs as costs


class RepairDependencies(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(cls.enterClassContext(TemporaryDirectory())) / "repo"
        build_product(root)
        pkg = root / "pkg"
        pkg.mkdir()
        cls.code = """from .reports import summarize_queue as summarize
from .index import Index

def run(item):
    return summarize(item), Index.lookup(item)
"""
        (pkg / "commands.py").write_text(cls.code)
        (pkg / "reports.py").write_text("""raise AssertionError('Do not import')
def summarize_queue(item):
    if item.enabled:
        from .counter import Counter as Stats
        book = Stats.open(item)
        return book.inspect(item)
    return 0

# This module-level import has the same method name as the real reader.
from .other import Other as Unused

def unrelated():
    return Unused.inspect()
""")
        (pkg / "index.py").write_text("class Index:\n    @staticmethod\n    def lookup(x): return x\n")
        (pkg / "counter.py").write_bytes("""class Counter:
    @classmethod
    def open(cls, item):
        book = cls(item)
        book.validate()
        return book
    def validate(self):
        return True
    def inspect(self, item):
        return self._get(item)
    def _get(self, item):
        return item.size
    def unrelated(self):
        return 'PRIVATE'
""".replace("\n", "\r\n").encode())
        (pkg / "other.py").write_text("class Other:\n    def inspect(self): return 'PRIVATE'\n")
        (pkg / "values.py").write_text("def save(row): row.update(category='sun')\n")
        cls.repo = GitRepository(root, "main")
        cls.repo.command("add", ".")
        cls.repo.command("commit", "-qm", "Conditional cost reporting")
        cls.head = cls.repo.resolve("main")
        (pkg / "counter.py").write_text("raise AssertionError('Dirty tree')\n")

    def setUp(self):
        fixture = costs.RepairTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.engine, self.task, self.policy = fixture.engine, fixture.task, fixture.policy
        self.engine.repo = self.repo
        self.engine.goal["objective"] = "Read the queue using summarize_queue"
        self.path = "pkg/commands.py"
        self.policy.update(allowed_paths=[self.path])
        self.policy["project_workflow"]["coordinated_review"] = "v1"
        self.task.update(head=self.head, working_set=[self.path])
        self.task["supplement"]["unfixed_head"] = self.head
        self.feedback = self.task["feedback"][-1]
        self.issue = dict(kind="correctness", severity="medium", description="Check pkg/counter.py:10")
        self.feedback.update(head=self.head, phase="architect_accept", findings=[self.issue])
        self.region = dict(id="d"*16, path=self.path, content=self.code, first_line=1, line_count=5,
                           whole_file=True, new_file=False)
        self.raw = dict(phase="developer", goal=self.engine.goal, sources={}, task={},
                        retrieval=dict(editable_regions=[self.region], context_followups_remaining=5))

    def packet(self):
        before = deepcopy((self.engine.state, self.raw))
        result = repair_sources(self.engine, self.raw)
        self.assertEqual(before, (self.engine.state, self.raw))
        self.assertEqual(result, self.repo.context(self.head, result, 12000))
        return result

    def test_both_early_and_late_diagnoses_deliver_the_complete_operation_and_disputed_reader(self):
        expected = ["pkg/counter.py#L9-L10", "pkg/reports.py#L2-L7", "pkg/counter.py#L2-L6",
                    "pkg/counter.py#L7-L8", "pkg/counter.py#L11-L12"]
        for message in ("Check pkg/counter.py:10", "Inspect pkg/counter.py#L9-L10",
                        "Check Counter.inspect after load", "Review Stats.inspect"):
            with self.subTest(message=message):
                self.issue["description"] = message
                self.assertEqual(list(self.packet()), expected)
        self.feedback.pop("findings")
        self.feedback.update(kind="production_checks", phase="verify",
                             detail="Check summarize_queue and Counter.inspect")
        self.task.pop("frozen_tests")
        self.task.pop("supplement")
        self.assertEqual(list(self.packet()), expected)

    def test_direct_qualified_and_anchored_imports(self):
        for message, query in (("Index.lookup", "pkg/index.py#L2-L3"),
                               ("pkg/reports.py:5", "pkg/reports.py#L2-L7")):
            with self.subTest(message=message):
                self.issue.update(kind="security", description=message)
                self.assertEqual(list(self.packet()), [query])

    def test_anchors_do_not_authorize_unrelated_or_protected_files(self):
        for message in ("pkg/other.py:2", "Other.inspect", "Unused.inspect", "pkg/counter.py:13", "pkg/counter.py:9999",
                        "../pkg/counter.py:10", "/tmp/pkg/counter.py:10", "Counter.unrelated"):
            with self.subTest(message=message), patch.dict(self.issue, description=message):
                self.assertFalse(self.packet())
        for key in ("test_paths", "critical_paths", "protected_paths", "allowed_paths"):
            with self.subTest(key=key), patch.dict(self.policy, {key: ["pkg/counter.py"]}):
                self.assertFalse(self.packet())
        for target, change in ((self.task, dict(requested_files=["pkg/counter.py"])),
                               (self.task, dict(critical=True)), (self.feedback, dict(head="old")),
                               (self.issue, dict(kind="testing")), (self.policy["reasoning"], dict(worker={})),
                               (self.policy["project_workflow"], dict(coordinated_review=None))):
            with self.subTest(change=change), patch.dict(target, change):
                self.assertFalse(self.packet())

    def test_existing_rows_and_actual_byte_and_path_limits_are_respected(self):
        first, = self.repo.context(self.head, ["pkg/counter.py#L9-L9"], 500)
        self.raw["sources"] = self.repo.context(self.head, [first], 500)
        remaining = self.packet()
        self.assertEqual(next(iter(remaining)), "pkg/counter.py#L10-L10")
        limits = self.policy["limits"]
        limits["context_files"] = 2
        limits["context_bytes"] = (len(self.code.encode()) + len(self.raw["sources"][first]["content"].encode())
                                   + len(remaining["pkg/counter.py#L10-L10"]["content"].encode()))
        self.assertEqual(list(self.packet()), ["pkg/counter.py#L10-L10"])
        limits["context_bytes"] -= 1
        self.assertFalse(self.packet())

    def test_delivery_on_final_turn_and_replay_of_new_and_legacy_requests(self):
        def prepare():
            view = deepcopy(self.raw)
            protect_delivery(self.engine, view, {})
            return view

        self.engine.state.update(model_calls=16)
        self.region["content"] += 'item["category"]\n'
        self.issue["description"] += " for category"
        ledger = self.engine.store.token_budget
        before = ledger.path.read_bytes()
        new = prepare()
        self.assertEqual(new["retrieval"]["context_followups_remaining"], 0)
        self.assertIn(b"def inspect", canonical(new["sources"]))
        with patch("agent_runtime.project_repair_dependencies.dependencies", return_value={}):
            old = prepare()
        self.assertIn(b"category='sun'", canonical(old["sources"]))
        for view in (old, new):
            pending = dict(kind="model", request=dict(payload=view))
            with patch.dict(self.engine.state, pending=pending, model_calls=20), patch.object(
                    ledger, "report", side_effect=AssertionError("repriced during replay")):
                self.assertEqual(prepare(), view)
        self.assertEqual(ledger.path.read_bytes(), before)
