"""Fixture selection uses immutable Git blobs, never imports or prior role prose."""
from pathlib import Path
import shutil
import tempfile
import unittest

from control_plane_core import context_checkpoint
from agent_runtime.context import context_revision
from agent_runtime.git import GitRepository
from agent_runtime.project import _inputs
from agent_runtime.project_test_sources import SEED_BYTES, SEED_FILES, test_sources as references
from agent_runtime.unittest_runner import command
from runtime_support import build_product, policy


@unittest.skipUnless(shutil.which("git"), "Needs a temporary Git repository")
class TestSources(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "product"
        build_product(self.root)
        self.repo = GitRepository(self.root, "main")
        self.policy = policy(self.root)
        self.policy["test_paths"] = ["tests/test_independent.py"]
        self.task = dict(working_set=["app.py"], spec_hash="item")
        self.task["base"] = self.commit({
            "scripts/tool": "entry point\n",
            "tests/test_history.py": "raise AssertionError('Do not import')\n",
            "tests/nested/__init__.py": "",
            "tests/nested/test_app.py": "# related by filename\n",
            "tests/not_a_package/test_history.py": "# unreachable by discovery\n",
            "tests/helper.py": "fixture\n",
        })

    def commit(self, files):
        for path, data in files.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data if isinstance(data, bytes) else data.encode())
        self.repo.command("add", ".")
        self.repo.command("commit", "-qm", "Snapshot")
        self.task["head"] = self.repo.resolve("main")
        return self.task["head"]

    def select(self, *patterns, related=()):
        self.policy["execution"]["commands"] = [
            command("tests", "results.xml", patterns, independent=self.policy["test_paths"][0],
                    related=related)]

    def paths(self, policy_hash="authority"):
        return references(self.repo, self.policy, self.task, objective="Show history", policy_hash=policy_hash)

    def test_exact_pattern_and_related_paths_use_the_runner_selection(self):
        self.select("test_history.py")
        self.assertEqual(self.paths(), ["tests/test_history.py"])
        self.select("test_history.py", related=["tests/nested/test_app.py"])
        self.assertEqual(self.paths(), ["tests/test_history.py", "tests/nested/test_app.py"])
        self.select("test_b*.py")
        self.assertEqual(self.paths(), ["tests/test_base.py"])

    def test_custom_argv_does_not_imply_unittest_discovery(self):
        self.select("test_history.py")
        self.policy["execution"]["commands"][0][2] = "raise AssertionError()"
        self.assertEqual(self.paths(), [])

    def test_existing_focused_project_rebuilds_runner_without_changing_selectors(self):
        self.policy.update(path_syntax="segments-v2", allowed_paths=["app.py"],
                           test_paths=["tests/test_agentctl_{id}.py"], auto_merge_ceiling="none")
        self.policy["execution"].update(kind="podman", image="example.invalid/test@sha256:" + "a" * 64,
                                        junit=[".agent-control-junit.xml"], cases=[])
        # Older project settings have no related_tests key and an old runner.
        settings = dict(policy=self.policy, unittest="tests", test_patterns=["test_history.py"])
        self.policy, _, plan = _inputs(settings, self.repo, self.task["head"], "Show history")
        self.assertIsNone(plan["related_tests"])
        self.assertEqual(self.paths(), ["tests/test_history.py"])

    def test_broad_selection_uses_goal_and_working_set_without_alphabetical_fillers(self):
        self.select()
        self.commit({f"tests/test_unrelated_{i}.py": "# ignored\n" for i in range(12)})
        self.assertEqual(self.paths(), ["tests/test_history.py", "tests/nested/test_app.py"])
        self.policy["limits"]["context_files"] = 1
        self.assertEqual(self.paths(), ["tests/test_history.py"])

    def test_design_shares_verified_file_references_without_notes_or_stale_content(self):
        self.select("test_history.py")
        base = self.task["base"]
        sources = self.repo.context(base, ["scripts/tool", "tests/helper.py", "README.md#L1-L1",
                                           "app.py", "tests/missing.py"], 1000)
        sources["tests/test_base.py"] = {"omitted": True}
        revision = context_revision(self.task, "authority")
        checkpoint = context_checkpoint({}, revision=revision, phase="test_design", sources=sources,
                                        summary="Use tests/test_base.py", requests={}, facts={})
        self.task["memory"] = {"test_design": checkpoint}
        result = dict(verdict="ready", base=base, head=base, spec_hash="item")
        self.task["role_results"] = {"test_design": result}
        self.commit({"scripts/tool": "changed\n", "tests/missing.py": "new\n", "app.py": "candidate\n"})
        (self.root / "tests/helper.py").write_text("dirty worktree\n")
        self.assertEqual(self.paths(), ["tests/test_history.py", "tests/helper.py", "README.md#L1-L1"])
        self.assertEqual(self.paths("other-authority"), ["tests/test_history.py"])
        checkpoint["sources"]["tests/helper.py"]["observed_sha256"] = "0" * 64
        self.assertEqual(self.paths(), ["tests/test_history.py", "README.md#L1-L1"])
        result["spec_hash"] = "other"
        self.assertEqual(self.paths(), ["tests/test_history.py"])

    def test_prefers_observed_launcher_and_suite_helpers_over_other_design_reads(self):
        self.select("test_history.py")
        (self.root / "scripts/tool").chmod(0o755)
        base = self.task["base"] = self.commit({
            "scripts/tool": "a" * 6030,
            "tests/helper.py": "b" * 6639,
            "tests/test_history.py": "c" * 8291,
            "another.py": "d" * 11289,
            "extra.py": "e" * 8982,
        })
        sources = self.repo.context(base, ["another.py", "extra.py#L1-L180",
                                           "scripts/tool", "tests/helper.py"], 100000)
        revision = context_revision(self.task, "authority")
        checkpoint = context_checkpoint({}, revision=revision, phase="test_design", sources=sources,
                                        summary="", requests={}, facts={})
        self.task["memory"] = {"test_design": checkpoint}
        self.task["role_results"] = {"test_design": dict(verdict="ready", base=base, head=base, spec_hash="item")}
        self.assertEqual(self.paths(), ["tests/test_history.py", "scripts/tool", "tests/helper.py"])

    def test_bounded_examples_exclude_binary_oversized_and_independent_files(self):
        self.select()
        self.commit({"tests/test_app_a.py": b"\0binary", "tests/test_app_b.py": "x" * (SEED_BYTES + 1),
                     "tests/test_independent.py": "# never a prior example",
                     **{f"tests/test_history_{i}.py": "x" * 200 for i in range(SEED_FILES + 1)}})
        paths = self.paths()
        self.assertEqual(len(paths), SEED_FILES)
        self.assertEqual(paths, self.paths())
        self.select("test_independent.py", "test_app_*.py", "test_base.py")
        self.assertEqual(self.paths(), ["tests/test_base.py"])
        self.policy["limits"]["context_bytes"] = 50
        self.assertEqual(self.paths(), [])

    def test_design_excerpt_never_displaces_a_second_fixture_when_the_full_file_fits(self):
        self.select("test_history.py", "test_z*.py")
        self.policy.update(project_workflow=dict(autonomous_repair="v1"))
        first, second = "tests/test_history.py", "tests/test_z.py"
        excerpt = first + "#L1-L40"
        base = self.task["base"] = self.commit({first: "# example\n"*1500, second: "# tests\n"*1100})
        self.task.update(risk="medium", role_results=dict(test_design=dict(
            verdict="ready", base=base, head=base, spec_hash="item")))
        prior = self.repo.context(base, [first, excerpt, second], 30000)
        self.task["memory"] = dict(test_design=context_checkpoint(
            {}, revision=context_revision(self.task, "authority"), phase="test_design",
            summary="", sources=prior, requests={}, facts={}))
        self.assertEqual(self.paths(), [first, second])
        self.policy["limits"]["context_bytes"] = 1000
        self.assertEqual(self.paths(), [excerpt])
