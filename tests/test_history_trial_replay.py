"""Private history diagnosis exercises real snapshots, discovery and sanitized evidence."""
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from agent_runtime.io import Closed, atomic_json, digest, read_json
from agent_runtime.store import authority_hash
from agent_runtime.verification import Verification
from scripts.history_trials import replay
from runtime_support import build_product, goal, policy


IMAGE = "docker.io/library/python@sha256:" + "a" * 64
TEST = "tests/test_history_usage_0123456789ab.py"
SOURCE = "agent_runtime/project.py"


@unittest.skipUnless(shutil.which("git"), "Trial snapshots need Git")
class Replay(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.product = home / "product"
        build_product(self.product)
        (self.product / "agent_runtime").mkdir()
        for path in replay.SOURCES:
            (self.product / path).write_text("value = 1\n")
        original = "import unittest\nclass Existing(unittest.TestCase):\n"
        (self.product / "tests/test_project_history.py").write_text(original + "".join(
            f"    def test_{n}(self): pass\n" for n in range(31)))
        (self.product / "tests/test_usage_core.py").write_text("from shared import Imported\n")
        (self.product / "shared.py").write_text("import unittest\nclass Imported(unittest.TestCase):\n"
                                                "    def test_imported(self): pass\n")
        base = self.commit()
        self.test = self.product / TEST
        self.test.write_text("import unittest\nfrom agent_runtime.project import value\n"
                             "class Frozen(unittest.TestCase):\n"
                             "    def helper(self):\n"
                             "        self.assertEqual(value, 1, 'PRIVATE_RESULT')\n"
                             "    def test_link(self):\n"
                             "        for variant in (1, 2):\n"
                             "            with self.subTest(secret='PRIVATE_CASE', variant=variant):\n"
                             "                self.helper()\n")
        self.head = self.commit()
        key = digest(os.fsencode(self.product))
        self.root = home / "agentctl" / key / "runs" / ("b"*32)
        self.root.mkdir(parents=True)
        for directory in (self.root, *self.root.parents[:3]):
            directory.chmod(0o700)
        self.git("clone", "--bare", "--no-hardlinks", ".", self.root / "product.git")
        config, objective = policy(self.product), goal()
        config.update(allowed_paths=list(replay.SOURCES), test_paths=[TEST])
        config["execution"].update(kind="podman", image=IMAGE, commands=[["NEVER_EXECUTE"]])
        self.state = self.root / "state.json"
        ids = [f"test_project_history.Existing:test_{i}" for i in range(31)] + ["shared.Imported:test_imported"]
        baseline = dict(head=base, passed=True, junit=dict(executed_identities=ids))
        frozen = dict(bindings=[dict(test_id="test_history_usage_0123456789ab.Frozen:test_link")])
        task = dict(head=self.head, base=base, baseline=baseline, frozen_tests=frozen)
        atomic_json(self.state, dict(policy=config, goal=objective, base=base, run_id=self.root.name,
                                     task=task, policy_hash=authority_hash(config, objective)))
        (self.product / SOURCE).write_text("value = 2\n")
        self.diff = self.git("diff", "--full-index", "--", SOURCE)
        self.zip = home / "example.zip"
        with zipfile.ZipFile(self.zip, "w") as archive:
            archive.writestr("__main__.py", "raise RuntimeError('must never run')")
            archive.writestr("example.patch", self.diff)
        self.output = StringIO()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.product, *args], stderr=subprocess.DEVNULL)

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "test fixture")
        return self.git("rev-parse", "HEAD").decode().strip()

    def test_reports_new_generated_failure_without_mutating_state_or_trusting_retained_argv(self):
        original = {f: f.read_bytes() for f in self.root.rglob("*") if f.is_file()}
        folders = []
        def check(verifier, argv, directory):
            folders.append(directory)
            self.assertEqual(verifier.config["image"], IMAGE)
            self.assertIn("python3", argv)
            self.assertNotIn("NEVER_EXECUTE", argv)
            self.assertFalse((directory / "scratch").exists())
            if "--identify" in argv:
                (directory / "scratch").touch()
                return subprocess.CompletedProcess(argv, 0, b"HISTORY_CHECKS_PASSED\n", b"")
            # Only the synthetic, trusted unittest fixture runs on this host.
            return subprocess.run([sys.executable, "-IBS", *argv[1:]], cwd=directory,
                                  capture_output=True, timeout=30)
        with patch.object(Verification, "command", check), redirect_stdout(self.output), \
                patch.object(Verification, "preflight", return_value=dict(
                    kind="podman", rootless=True, resource_limits="delegated")):
            self.assertFalse(replay.replay(self.root, self.head, self.zip))
        text = self.output.getvalue()
        self.assertIn("original | base 32 | generated 1 | failing methods 0", text)
        self.assertIn("patched | base 32 | generated 1 | failing methods 1 | failure events 2 | error events 0", text)
        self.assertIn("new generated test_history_usage_0123456789ab.Frozen:test_link", text)
        self.assertIn(TEST + " | definition 6", text)
        self.assertNotIn("PRIVATE", text)
        self.assertFalse(any(path.exists() for path in folders))
        self.assertEqual(len(folders), 4)
        self.assertEqual({f: f.read_bytes() for f in self.root.rglob("*") if f.is_file()}, original)
        self.assertEqual(self.git("diff", "--full-index", "--", SOURCE), self.diff)

    def test_refuses_wrong_authority_run_head_and_rootful_transport(self):
        saved = read_json(self.state)
        for name, state in (("id", dict(saved, run_id="a"*32)), ("policy", dict(saved, policy_hash="b"*64)),
                            ("head", dict(saved, task=dict(saved["task"], head="0"*40)))):
            with self.subTest(name=name), self.assertRaises(Closed):
                atomic_json(self.state, state)
                replay.open_trial(self.root, self.head)
        atomic_json(self.state, saved)
        with patch.object(Verification, "command") as command, redirect_stdout(self.output), \
                patch.object(Verification, "preflight", return_value=dict(
                    kind="podman", rootless=False, resource_limits="delegated")), self.assertRaises(Closed):
            replay.replay(self.root, self.head, self.zip)
        command.assert_not_called()

    def test_refuses_test_edits_and_mismatched_hashes(self):
        self.test.write_text("pass\n")
        (self.product / SOURCE).write_text("value = 1\n")
        for diff in (self.git("diff", "--full-index", "--", TEST), b"", self.diff.replace(b"value = 2", b"value = 4")):
            with self.assertRaises(Closed):
                replay.overlay(self.product, diff)
        self.assertEqual((self.product / SOURCE).read_text(), "value = 1\n")

    def test_refuses_ambiguous_and_nonlocal_zip_members(self):
        for names in (["x.patch", "y.PATCH"], ["../other.patch"], ["a/b.patch"], ["no_patch.txt"]):
            with self.subTest(names=names):
                with zipfile.ZipFile(self.zip, "w") as archive:
                    for path in names:
                        archive.writestr(path, self.diff)
                with self.assertRaises(Closed):
                    replay.read_patch(self.zip)

    def test_refuses_unexplained_exits_skips_and_stale_reports(self):
        _, execution, _, _, _ = replay.open_trial(self.root, self.head)
        copies = replay.Copies(self.product, self.head, {})
        for code, result in ((0, "<failure/>"), (1, ""), (0, "<skipped/>"), (125, "<error/>")):
            def execute(argv, directory):
                (directory / replay.REPORT).write_text(
                    f'<testsuite><testcase classname="a.B" name="test_x">{result}</testcase></testsuite>')
                return subprocess.CompletedProcess(argv, code)
            with self.subTest(code=code, result=result), patch.object(Verification, "command", side_effect=execute), \
                    self.assertRaises(Closed):
                replay.run_suite(copies, execution)
        (self.product / replay.REPORT).touch()
        with patch.object(Verification, "command") as command, self.assertRaises(Closed):
            replay.run_suite(copies, execution)
        command.assert_not_called()

    def test_untrusted_ids_and_tracebacks_are_not_forwarded(self):
        method = "test_history_usage_0123456789ab.Frozen:test_link"
        for identity in (method + "\nPRIVATE", method + "PRIVATE", method.replace("Frozen", "PRIVATE")):
            self.assertEqual(replay.location(self.product, TEST, identity, "PRIVATE"), "undisclosed test")
        detail = (f'  File "/workspace/{TEST}", line 9, in test_link\n'
                  f'  File "/workspace/{TEST}", line 5, in helper\n'
                  f'  File "/workspace/{TEST}", line 5, in helper\n'
                  f'  File "/workspace/{TEST}", line 1500, in PRIVATE\n'
                  '  File "/workspace/other.py", line 7, in PRIVATE\nPRIVATE')
        self.assertEqual(replay.location(self.product, TEST, method, detail),
                         f"{method} | {TEST} | definition 6 | reported frames 9,5")
        for wrong in ("../" + TEST, "tests/test_usage_core.py"):
            self.assertEqual(replay.location(self.product, wrong, method, detail), "undisclosed test")

    def test_missing_frozen_test_or_unexplained_cli_failure_cannot_pass(self):
        repo, execution, original, bound, tests = replay.open_trial(self.root, self.head)
        copies = replay.Copies(self.product, self.head, {})
        observation = dict(junit=dict(executed_identities=["test_project_history.Existing:test_1"],
                           skipped_identities=[], failed_identities=[], error_identities=[], details={}), passed=True)
        with patch.object(replay, "run_suite", return_value=observation), redirect_stdout(self.output):
            for cli in (True, False):
                with patch.object(replay, "external_checks", return_value=cli), self.assertRaises(Closed):
                    replay.inspect("patched", copies, execution, original, bound, tests)

    def test_exact_identity_set_preserved_and_original_failures_distinguished(self):
        _, execution, original, bound, tests = replay.open_trial(self.root, self.head)
        copies = replay.Copies(self.product, self.head, {})
        suite = dict(executed_identities=sorted(original | bound), skipped_identities=[],
                     failed_identities=[], error_identities=[], details={})
        with patch.object(replay, "run_suite") as observe, redirect_stdout(self.output), \
                patch.object(replay, "external_checks", return_value=True):
            observe.return_value = dict(junit=suite, passed=True, events=dict(failure=0, error=0))
            result = replay.inspect("original", copies, execution, original, bound, tests)
            self.assertTrue(result[2])
            suite["failed_identities"] = ["shared.Imported:test_imported"]
            # Even a contradictory green report cannot waive a failing identity.
            self.assertFalse(replay.inspect("patched", copies, execution, original, bound, tests, result)[2])
            self.assertIn("new base shared.Imported:test_imported", self.output.getvalue())
            suite["failed_identities"] = []
            suite["executed_identities"].remove("shared.Imported:test_imported")
            with self.assertRaises(Closed):
                replay.inspect("patched", copies, execution, original, bound, tests, result)
