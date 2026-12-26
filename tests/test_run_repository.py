"""The Git repository that a run owns, and the effects that write into it.

An effect that writes only inside the run directory is a note, not a lock. Whoever
decides next, the controller or the owner, can leave it behind.
"""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.actions import action
from agent_runtime.controller import Controller
from agent_runtime.decisions import owner_actions
from agent_runtime.git import GitRepository, names_repository
from agent_runtime.io import Closed, Unavailable, digest, run
from runtime_support import InProcessProvider, build_product, goal, policy


class Crash(BaseException):
    pass


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.product = self.root / "product"
        build_product(self.product)
        (self.product / "src").mkdir()
        (self.product / "src/příručka.md").write_text("Žluťoučký kůň: value()\n")
        (self.product / "legacy.py").write_bytes("# v\xe1lue() caf\xe9 value()\n".encode("latin-1"))
        (self.product / "src/tool.sh").write_text("echo value\n")
        (self.product / "src/tool.sh").chmod(0o755)
        run(["git", "-C", str(self.product), "add", "--all"])
        run(["git", "-C", str(self.product), "commit", "--message", "More files"])
        self.repo = GitRepository.initialize(self.product, self.root / "run.git", policy(self.product))
        self.base = self.repo.resolve("main")

    def commit(self, files, effect="effect"):
        """None as content deletes the file."""
        edits = []
        for path, content in files.items():
            old = self.repo.read(self.base, path)
            edits.append({"path": path, "delete": content is None, "content": content or "",
                          "expected_sha256": digest(old) if old is not None else ""})
        return self.repo.commit(self.base, edits, effect, allowed=["*"], protected=[])

    def test_search_finds_files_of_any_name_and_encoding(self):
        found = self.repo.search(self.base, ["value()", "Žluťoučký", "nowhere"])
        self.assertEqual([row["path"] for row in found["value()"]["matches"]],
                         ["README.md", "app.py", "legacy.py", "src/příručka.md", "tests/test_base.py"])
        self.assertEqual(found["Žluťoučký"]["matches"], [
            {"path": "src/příručka.md", "excerpt": "src/příručka.md#L1-L25"}])
        self.assertEqual(found["nowhere"]["total_files"], 0)

    def test_edits_delete_move_and_replace_files(self):
        head = self.commit({"src/tool.sh": None, "src/moved.sh": "echo value\n", "README.md/index.md": "Read this.\n",
                            "README.md": None, "app.py": "def value():\n    return 2\n"})
        before, after = self.repo.tree(self.base), self.repo.tree(head)
        self.assertEqual(before.keys() - after.keys(), {"src/tool.sh", "README.md"})
        self.assertEqual(after.keys() - before.keys(), {"src/moved.sh", "README.md/index.md"})
        self.assertEqual(self.repo.changed(self.base, head),
                         ["README.md", "README.md/index.md", "app.py", "src/moved.sh", "src/tool.sh"])
        self.assertEqual(self.repo.read(head, "app.py"), b"def value():\n    return 2\n")

    def test_the_repository_of_the_caller_is_neither_read_nor_changed(self):
        other = self.root / "other"
        build_product(other)

        def content():
            return {path: path.read_bytes() for path in other.rglob("*") if path.is_file()}

        before = content()
        inherited = {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other), "GIT_NAMESPACE": "caller",
                     "GIT_INDEX_FILE": str(other / ".git/index"), "GIT_OBJECT_DIRECTORY": str(other / ".git/objects")}
        with patch.dict(os.environ, inherited):
            self.assertEqual(self.repo.resolve("main"), self.base)
            head = self.commit({"app.py": "def value():\n    return 2\n"})
            merge = self.repo.merge_local(self.base, head, "merge")
            copy = GitRepository.initialize(self.product, self.root / "second.git", policy(self.product))
            self.assertEqual(copy.resolve("main"), self.base)
        self.assertEqual(self.repo.resolve("main"), merge)
        self.assertEqual(content(), before)

    def test_only_the_merge_of_this_candidate_is_recognised(self):
        head, other = self.commit({"app.py": "value = 2\n"}), self.commit({"app.py": "value = 3\n"}, "other")
        self.assertIsNone(self.repo.merged_locally(self.base, head))
        merge = self.repo.merge_local(self.base, head, "merge")
        self.assertEqual(self.repo.merged_locally(self.base, head), merge)
        self.assertIsNone(self.repo.merged_locally(self.base, other))

    def test_github_ignores_the_letter_case_of_a_repository(self):
        for url in ("https://github.com/Owner/Product", "https://GitHub.com/owner/product.git", "git@github.com:OWNER/product.git"):
            self.assertTrue(names_repository(url, "owner/Product"), url)
        for url in ("https://github.com/owner/product2", "https://example.com/owner/product", "https://github.com/owner/product.git/x"):
            self.assertFalse(names_repository(url, "owner/product"), url)


class EffectTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def start(self, name="run", transform=None):
        product = self.root / (name + "-product")
        build_product(product)
        engine = Controller.start(self.root / name, policy(product), goal(), trusted_local=True)
        engine.reasoning = InProcessProvider(transform)
        return engine

    def drive(self, engine, phase=None):
        for _ in range(60):
            report = engine.tick()
            if report["status"] != "RUNNING" or report["phase"] == phase:
                return report
        self.fail("The run did not converge")

    def act(self, engine, name):
        """The controller of the next step reads the state that the owner command has saved."""
        report = action(engine.root, name)
        following = Controller(engine.root, reasoning=InProcessProvider())
        return report["status"], following

    def test_only_an_effect_inside_the_run_directory_is_superseded(self):
        store = self.start().store

        def interrupted(_):
            raise Unavailable("interrupted")

        with self.assertRaises(Unavailable):
            store.effect("publish", {"head": 1}, interrupted)
        with self.assertRaisesRegex(Closed, "different effect remains pending"):
            store.effect("verify", {"head": 2}, lambda _: {})
        epoch = store.state["effect_epoch"]
        store.release("owner cancel")
        self.assertEqual(store.state["effect_epoch"], epoch + 1)  # A repeated write is a new request.
        with self.assertRaises(Unavailable):
            store.effect("commit", {"head": 3}, interrupted)
        self.assertEqual(store.effect("verify", {"head": 4}, lambda _: {"passed": True}), {"passed": True})
        self.assertEqual([(row["kind"], row["released"]) for row in store.state["abandoned_effects"]],
                         [("publish", "owner cancel"), ("commit", "superseded by verify")])
        self.assertEqual(store.state["effect_epoch"], epoch + 1)
        self.assertIsNone(store.state["pending"])

    def test_a_commit_that_git_refuses_does_not_hold_the_owner(self):
        def beneath_a_file(payload, proposal, _):
            if payload["phase"] == "architect":
                proposal["working_set"] = ["README.md/notes.py"]
            if payload["phase"] == "developer":
                proposal["edits"] = [{"path": "README.md/notes.py", "expected_sha256": "", "delete": False, "content": "1\n"}]

        for command, status in (("cancel", "CANCELLED"), ("replan", "RUNNING")):
            with self.subTest(command=command):
                engine = self.start(command, beneath_a_file)
                self.assertEqual(self.drive(engine)["status"], "BLOCKED_POLICY")
                self.assertEqual(engine.state["pending"]["kind"], "commit")
                self.assertLessEqual({"cancel", "replan"}, set(owner_actions(engine.state)))
                outcome, engine = self.act(engine, command)
                self.assertEqual(outcome, status)
                self.assertIsNone(engine.state["pending"])
                if command == "replan":
                    self.assertEqual(self.drive(engine)["status"], "COMPLETED")

    def test_an_interrupted_local_merge_is_found_before_the_owner_leaves(self):
        for command, status in (("cancel", "CANCELLED"), ("replan", "COMPLETED")):
            with self.subTest(command=command):
                engine = self.start(command)
                self.assertEqual(self.drive(engine, "merge")["phase"], "merge")
                with patch("agent_runtime.store._record_result", side_effect=Crash), self.assertRaises(Crash):
                    engine.tick()
                merge = engine.repo.resolve("main")
                outcome, engine = self.act(engine, command)
                self.assertEqual((outcome, engine.task["phase"]), ("RUNNING", "postmerge"))
                self.assertEqual(self.drive(engine)["status"], status)
                self.assertEqual((engine.state["completed"], engine.state["criteria_head"]), (["TASK-1"], merge))
                self.assertEqual(engine.repo.resolve("main"), merge)

    def test_a_refused_owner_command_keeps_the_place_where_the_run_stopped(self):
        engine = self.start()
        self.drive(engine, "verify")
        engine.hold("Something to decide")
        engine.hold("The command was refused", kind="BLOCKED_POLICY")
        self.assertEqual((engine.task["phase"], engine.task["resume_phase"]), ("await_human", "verify"))


if __name__ == "__main__":
    unittest.main()
