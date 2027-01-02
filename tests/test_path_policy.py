"""Path contracts from planning through the broker, Git and owner decisions."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_runtime.authorization import work_critical_paths
from agent_runtime.contracts import validate_configuration
from agent_runtime.controller import Controller
from agent_runtime.git import GitRepository, safe_path
from agent_runtime.io import Closed
from agent_runtime.paths import LEGACY, SEGMENTS, edit_scope, is_critical, may_write, path_report
from agent_runtime.worker import ReferenceWorker, binding
from runtime_support import InProcessProvider, build_product, goal, policy


class PathRulesTests(unittest.TestCase):
    def test_syntax_is_independent_of_edit_authority(self):
        self.assertEqual(safe_path("深い/část/.github/workflows/test.yml"), "深い/část/.github/workflows/test.yml")
        for path in ("", ".", "../x", "/src", "src/./a", "src//a", "src/.git/a", "a\x7fb", "a\\b"):
            with self.subTest(path=path), self.assertRaises(Closed):
                safe_path(path)
        for syntax in (LEGACY, SEGMENTS):
            for path in ("AGENTS.md", "docs/nested/AGENTS.md", ".github/actions/a/run",
                         ".agent-control/x/y", "pkg/.agent-control/config", "pkg/.github/x"):
                with self.subTest(path=path, syntax=syntax):
                    self.assertFalse(may_write(path, allowed=["**"], protected=[], path_syntax=syntax))

    def test_segment_and_legacy_matchers_have_distinct_explicit_scope(self):
        config = policy(Path("/product"))
        config.update(allowed_paths=["src/*.py"], critical_paths=["src/?.py"])
        self.assertTrue(may_write("src/lib/a.py", **edit_scope(config, tester=False)))
        config["path_syntax"] = SEGMENTS
        scope = edit_scope(config, tester=False)
        self.assertTrue(may_write("src/file.py", **scope))
        self.assertFalse(may_write("src/lib/file.py", **scope))
        self.assertTrue(is_critical("src/a.py", config))
        self.assertFalse(is_critical("src/lib/a.py", config))
        config.update(allowed_paths=["src/**/**/[A-Z]*.py"], test_paths=["src/**/Test*.py"],
                      protected_paths=["src/private/**"], critical_paths=["src/**/A.py"])
        for path, dev, tester in (("src/A.py", True, False), ("src/x/y/A.py", True, False),
                                  ("src/x/abc.py", False, False), ("src/y/Test.py", False, True),
                                  ("src/private/z/Test.py", False, False), ("src/private/A.py", False, False)):
            with self.subTest(path=path):
                self.assertEqual(may_write(path, **edit_scope(config, tester=False)), dev)
                self.assertEqual(may_write(path, **edit_scope(config, tester=True)), tester)
        self.assertTrue(is_critical("src/x/y/A.py", config))
        self.assertTrue(may_write("src/" + "a/" * 1100 + "A.py", **edit_scope(config, tester=False)))

    def test_invalid_recursive_forms_rejected_before_start(self):
        config = policy(Path("/product"))
        for pattern in ("src//a", "foo/**.txt", "foo/***/bar", "src/../*", "/etc/*", "src/"):
            with self.subTest(pattern=pattern), self.assertRaises(Closed):
                validate_configuration({**config, "path_syntax": SEGMENTS, "protected_paths": [pattern]}, goal())
        config["allowed_paths"] = ["src/**.txt"]
        validate_configuration(config, goal())
        self.assertEqual(path_report(config)["status"], "incompatible_patterns")
        for protected in ("src/**", ["src/ab**"]):
            with self.subTest(protected=protected), self.assertRaises(Closed):
                may_write("src/a", allowed=["**"], protected=protected, path_syntax=SEGMENTS)


class OperationalPathTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        product = self.root / "product"
        build_product(product)
        self.config = policy(product)
        self.config.update(path_syntax=SEGMENTS, adaptive_agent_graph=True, challenge=False)

    def start(self, transform=None):
        engine = Controller.start(self.root / "run", self.config, goal(), trusted_local=True)
        engine.reasoning = InProcessProvider(transform)
        return engine

    def drive(self, engine, until=None):
        for _ in range(50):
            result = engine.tick()
            if result["status"] != "RUNNING" or result["phase"] == until:
                return result
        self.fail("Run did not reach a decision")

    def test_changed_paths_include_both_sides_of_a_rename(self):
        repo = GitRepository(self.config["product"], "main")
        base = repo.resolve("main")
        repo.text("config", "diff.renames", "true")
        repo.text("mv", "app.py", "other name.py")
        repo.text("commit", "-qm", "Rename without changing contents")
        self.assertCountEqual(repo.changed(base, repo.resolve("main")), ["app.py", "other name.py"])

    def test_preview_counts_changes_to_all_categories_on_exact_base(self):
        self.config.update(allowed_paths=["*.py"], protected_paths=["*.py"],
                           test_paths=["*.py"], critical_paths=["*.py"])
        (self.root / "product" / "tests" / "untracked.py").write_text("# local only\n")
        report = path_report(self.config)
        self.assertEqual(report["status"], "compared")
        self.assertEqual(report["different"], 2)
        self.assertEqual(report["by_group"], dict(allowed_paths=2, protected_paths=2, test_paths=2, critical_paths=2))
        self.assertEqual([x["path"] for x in report["examples"]], ["tests/test_base.py", "tools/test.py"])
        self.assertEqual(report["examples"][0][SEGMENTS], [])
        self.assertEqual(report["base"], GitRepository(self.config["product"], "main").resolve("main"))
        self.assertEqual(path_report({**self.config, "product": str(self.root / "missing")})["status"], "unavailable")

    def test_preview_surfaces_newly_permitted_paths_and_caps_examples(self):
        self.config.pop("path_syntax")
        self.config["allowed_paths"] = ["src/**/*.py"]
        with patch.object(GitRepository, "tree", return_value={f"src/{i}.py": None for i in range(25)}):
            report = path_report(self.config)
        self.assertEqual(report["syntax"], LEGACY)
        self.assertEqual(report["different"], 25)
        self.assertEqual(len(report["examples"]), 20)
        self.assertEqual(report["examples"][0], {"path": "src/0.py", LEGACY: [], SEGMENTS: ["allowed_paths"]})

    def test_plan_rejects_recursive_expansion_before_edits(self):
        def propose(payload, result, _call):
            if payload["phase"] == "architect":
                result["working_set"] = ["src/lib.py"]
        engine = self.start(propose)
        result = self.drive(engine)
        self.assertEqual(result["status"], "BLOCKED_POLICY")
        self.assertIn("working set", result["reason"])
        self.assertIsNone(engine.state["pending"])
        self.assertEqual(engine.task["head"], engine.task["base"])

    def test_tester_broker_and_direct_commit_enforce_same_policy(self):
        engine = self.start()
        self.assertEqual(self.drive(engine, "tester")["phase"], "tester")
        path = "tests/test_more/sub.py"
        edit = {"path": path, "delete": False, "content": "# New test\n", "expected_sha256": ""}
        with self.assertRaisesRegex(Closed, "path authority"):
            engine.repo.commit(engine.task["head"], [edit], "check", **edit_scope(self.config, tester=True))
        with patch("agent_runtime.worker.AppServerWorker") as transport:
            config = dict(self.config["reasoning"], worker={})
            worker = ReferenceWorker(Mock(config=config), engine)
            def stage(_identity, _prompt, _schema, broker, _effect_id, _model):
                broker.call("stage_edits", {"edits": [{**edit, "expected_sha256": "absent"}]})
            transport.return_value.execute.side_effect = stage
            payload = {"phase": "tester", "worker_binding": binding(engine, engine.task, "tester"), "effect_id": "test"}
            with self.assertRaisesRegex(Closed, "path authority"):
                worker.execute(payload, {}, "check")

    def test_critical_test_file_requires_candidate_approval(self):
        self.config["critical_paths"] = ["tests/**/test_*.py"]
        engine = self.start()
        result = self.drive(engine)
        self.assertEqual(result["status"], "NEEDS_DECISION", result)
        self.assertEqual(result["approval_purpose"], "candidate-merge")
        self.assertEqual(work_critical_paths(engine.state), ["tests/test_task_1.py"])
        self.assertEqual(engine.reasoning.calls[0]["authority"]["path_syntax"], SEGMENTS)
