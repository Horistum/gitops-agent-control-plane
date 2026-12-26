"""The Git repository that a run owns, and the effects that write into it.

An effect that writes only inside the run directory is a note, not a lock. Whoever
decides next, the controller or the owner, can leave it behind.
"""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.actions import action
from agent_runtime.controller import Controller
from agent_runtime.decisions import owner_actions
from agent_runtime.git import LOCATION, GitRepository, names_repository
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
        (self.product / "data.bin").write_bytes(b"\0value()\n")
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

    def test_search_finds_non_ascii_names_and_files_that_are_not_utf_8(self):
        found = self.repo.search(self.base, ["value()", "Žluťoučký", "nowhere"])
        self.assertEqual([row["path"] for row in found["value()"]["matches"]],
                         ["README.md", "app.py", "legacy.py", "src/příručka.md", "tests/test_base.py"])
        self.assertEqual(found["Žluťoučký"]["matches"], [
            {"path": "src/příručka.md", "excerpt": "src/příručka.md#L1-L25"}])
        self.assertEqual(found["nowhere"]["total_files"], 0)
        with self.assertRaisesRegex(Closed, "Source search failed"):
            self.repo.search("0" * 40, ["value()"])

    def test_search_does_not_depend_on_the_length_of_the_matching_lines(self):
        blob = self.repo.text("hash-object", "-w", "--stdin", data=b"\n\n" + b"value();" * 100_000)
        tree = self.repo.text("mktree", data="".join(f"100644 blob {blob}\t{n:02}.js\n" for n in range(25)).encode())
        found = self.repo.search(self.repo._commit_tree(tree, [self.base], "bundles"), ["value()"])["value()"]
        self.assertEqual((found["total_files"], len(found["matches"]), found["truncated"]), (25, 24, True))
        self.assertEqual(found["matches"][23], {"path": "23.js", "excerpt": "23.js#L1-L27"})

    def test_a_file_name_that_is_not_utf_8_is_named(self):
        blob = self.repo.text("hash-object", "-w", "--stdin", data=b"value()\n")
        tree = self.repo.text("mktree", "-z", data=f"100644 blob {blob}\t".encode() + b"caf\xe9.md\0")
        revision = self.repo._commit_tree(tree, [self.base], "name")
        for name, read in (("tree", self.repo.tree), ("search", lambda head: self.repo.search(head, ["value"])),
                           ("changed", lambda head: self.repo.changed(self.base, head))):
            with self.subTest(name), self.assertRaisesRegex(Closed, r"must be UTF-8: b'caf\\xe9\.md'"):
                read(revision)

    def test_the_git_settings_of_the_operator_do_not_change_what_a_run_reads(self):
        head = self.commit({"app.py": "def value():\n    return 2\n"})
        merge = self.repo.text("cat-file", "commit", self.repo.merge_local(self.base, head, "merge"))
        signature = "\ngpgsig -----BEGIN PGP SIGNATURE-----\n \n -----END PGP SIGNATURE-----\n\n"
        signed = self.repo.text("hash-object", "-t", "commit", "-w", "--stdin",
                                data=merge.replace("\n\n", signature, 1).encode())
        program, settings = self.root / "gpg", self.root / "settings"
        program.write_text("#!/bin/sh\necho 'gpg: Signature made by someone' >&2\nexit 2\n")
        program.chmod(0o755)
        settings.write_text(f"[color]\n\tui = always\n[log]\n\tshowSignature = true\n[gpg]\n\tprogram = {program}\n")
        with patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(settings)):
            self.assertIn("gpg:", self.repo.text("show", "-s", "--format=%P", signed))
            self.assertEqual(self.repo.parents(signed), [self.base, head])
            self.assertEqual(self.repo.search(self.base, ["value()"])["value()"]["total_files"], 5)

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
                     "GIT_AUTHOR_NAME": "Caller", "GIT_AUTHOR_DATE": "2020-01-01T00:00:00+0000",
                     "GIT_INDEX_FILE": str(other / ".git/index"), "GIT_OBJECT_DIRECTORY": str(other / ".git/objects")}
        with patch.dict(os.environ, inherited):
            self.assertEqual(self.repo.resolve("main"), self.base)
            head = self.commit({"app.py": "def value():\n    return 2\n"})
            merge = self.repo.merge_local(self.base, head, "merge")
            copy = GitRepository.initialize(self.product, self.root / "second.git", policy(self.product))
            self.assertEqual(copy.resolve("main"), self.base)
        self.assertEqual(self.repo.resolve("main"), merge)
        self.assertEqual(content(), before)
        self.assertEqual(self.commit({"app.py": "def value():\n    return 2\n"}), head)  # the same identity and date
        local = run(["git", "rev-parse", "--local-env-vars"]).stdout.decode().split()
        self.assertLessEqual({*local, "GIT_NAMESPACE", "GIT_QUARANTINE_PATH"} - {"GIT_CONFIG_COUNT"}, LOCATION)

    def test_a_run_starts_whatever_name_the_operator_gives_to_remotes(self):
        origin, rules = "https://github.com/owner/product.git", policy(self.product)
        run(["git", "-C", str(self.product), "remote", "add", "origin", origin])
        rules["publication"].update(kind="github", repository="owner/product")
        renamed = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "clone.defaultRemoteName", "GIT_CONFIG_VALUE_0": "upstream"}
        with patch.dict(os.environ, renamed), patch.object(GitRepository, "remote_base", lambda repo: repo.resolve("main")):
            copy = GitRepository.initialize(self.product, self.root / "second.git", rules)
        self.assertEqual(copy.text("remote", "-v").split("\n")[0], f"origin\t{origin} (fetch)")

    def test_only_the_merge_of_this_candidate_is_recognised(self):
        head, other = self.commit({"app.py": "value = 2\n"}), self.commit({"app.py": "value = 3\n"}, "other")
        self.assertIsNone(self.repo.merged_locally(self.base, head))
        merge = self.repo.merge_local(self.base, head, "merge")
        self.assertEqual(self.repo.merged_locally(self.base, head), merge)
        self.assertIsNone(self.repo.merged_locally(self.base, other))
        later = self.repo.commit(merge, [{"path": "later.md", "delete": False, "content": "Later\n", "expected_sha256": ""}],
                                 "later", allowed=["*"], protected=[])
        self.repo.merge_local(merge, later, "later merge")
        self.assertEqual(self.repo.merged_locally(self.base, head), merge)

    def test_only_a_conflict_is_called_a_conflict(self):
        ours, theirs = self.commit({"app.py": "value = 1\n"}, "ours"), self.commit({"app.py": "value = 2\n"}, "theirs")
        with self.assertRaisesRegex(Closed, "has conflicts"):
            self.repo.refresh_base(ours, theirs, "refresh")
        unrelated = self.repo._commit_tree(self.repo.text("rev-parse", self.base + "^{tree}"), [], "unrelated")
        with self.assertRaises(Closed) as caught:
            self.repo.refresh_base(ours, unrelated, "refresh")
        self.assertEqual(caught.exception.code, "PROCESS_FAILED")
        self.assertIn("unrelated histories", caught.exception.details["stderr_excerpt"])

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

        def reserved(identity):
            self.assertEqual(store.state["pending"]["id"], identity)
            return {"passed": True}

        for kind in ("publish", "merge", "close-pr"):
            with self.subTest(kind):
                with self.assertRaises(Unavailable):
                    store.effect(kind, {"head": 1}, interrupted)
                with self.assertRaisesRegex(Closed, "different effect remains pending"):
                    store.effect("model", {"head": 2}, lambda _: {})
                epoch = store.state["effect_epoch"]
                store.release("owner cancel")
                self.assertEqual(store.state["effect_epoch"], epoch + 1)  # A repeated write is a new request.
        for kind in ("commit", "negative-control-commit", "refresh-base", "verify"):
            with self.subTest(kind):
                with self.assertRaises(Unavailable):
                    store.effect(kind, {"head": 3}, interrupted)
                self.assertEqual(store.effect("another", {"after": kind}, reserved), {"passed": True})
                self.assertEqual(store.state["abandoned_effects"][-1]["released"], "superseded by another")
        self.assertEqual((store.state["effect_epoch"], store.state["pending"]), (epoch + 1, None))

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
        for command, status in (("cancel", "CANCELLED"), ("replan", "COMPLETED"), ("continue", "COMPLETED")):
            with self.subTest(command=command):
                engine = self.start(command)
                self.assertEqual(self.drive(engine, "merge")["phase"], "merge")
                with patch("agent_runtime.store._record_result", side_effect=Crash), self.assertRaises(Crash):
                    engine.tick()
                merge = engine.repo.resolve("main")
                outcome, engine = self.act(engine, command)
                self.assertEqual((outcome, engine.task["phase"]), ("RUNNING", "merge" if command == "continue" else "postmerge"))
                self.assertEqual(self.drive(engine)["status"], status)
                self.assertEqual((engine.state["completed"], engine.state["criteria_head"]), (["TASK-1"], merge))
                self.assertEqual(engine.repo.resolve("main"), merge)

    def test_a_repository_that_cannot_be_read_does_not_hold_the_owner(self):
        engine = self.start()
        self.drive(engine, "verify")
        shutil.rmtree(engine.root / "product.git")
        with self.assertRaises(Unavailable):
            action(engine.root, "cancel")
        self.assertEqual(self.act(engine, "cancel")[0], "CANCELLED")

    def test_a_run_goes_on_after_a_lost_receipt_is_restored(self):
        engine = self.start()
        self.drive(engine, "independent_baseline")
        with patch.object(engine.verification, "observe", side_effect=Crash), self.assertRaises(Crash):
            engine.tick()
        pending, calls = engine.state["pending"], engine.state["model_calls"]
        self.assertEqual(pending["kind"], "verify")
        lost = next(identity for identity, row in engine.state["receipts"].items() if row["kind"] == "negative-control-commit")
        receipt = engine.root / "receipts" / (lost + ".json")
        content = receipt.read_bytes()
        receipt.unlink()
        self.assertEqual(engine.tick()["diagnostic"]["code"], "RECEIPT_MISSING")
        self.assertEqual(engine.state["pending"], pending)
        receipt.write_bytes(content)
        outcome, engine = self.act(engine, "reconcile")
        self.assertEqual((outcome, engine.tick()["phase"]), ("RUNNING", "independent_verify"))
        self.assertEqual(engine.state["model_calls"], calls)

    def test_a_refused_owner_command_keeps_the_place_where_the_run_stopped(self):
        engine = self.start()
        self.drive(engine, "verify")
        engine.hold("Something to decide")
        engine.hold("The command was refused", kind="BLOCKED_POLICY")
        self.assertEqual((engine.task["phase"], engine.task["resume_phase"]), ("await_human", "verify"))


if __name__ == "__main__":
    unittest.main()
