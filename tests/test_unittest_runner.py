"""Use real isolated child processes and the controller's own evidence reader."""
from pathlib import Path
import tempfile
import textwrap
import unittest

from control_plane_core import acceptance_evidence
from control_plane_core.schema import validate_instance
from agent_runtime.contracts import ARGV
from agent_runtime.io import Closed
from agent_runtime.unittest_runner import command
from agent_runtime.verification import Verification, junit


class UnittestRunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "tests").mkdir()
        self.runner = Verification({"kind": "trusted-local", "timeout": 20})

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content))

    def observe(self, exit_code, directory="tests", report="results/tests.xml"):
        argv = command(directory, report)
        validate_instance(argv, ARGV)
        result = self.runner.command(argv, self.root)
        self.assertEqual(result.returncode, exit_code, result.stderr)
        return junit(self.root, [report])

    def test_scoped_identities_and_imports_with_or_without_test_package(self):
        self.write("app.py", "value = 1")
        self.write("src/other.py", "value = 1")
        for module in ("first", "second"):
            self.write(f"tests/test_{module}.py", """
                import unittest, app, other
                class Behavior(unittest.TestCase):
                    def test_value(self):
                        self.assertEqual(app.value, other.value)
            """)
        names = ["test_first.Behavior:test_value", "test_second.Behavior:test_value"]
        self.assertEqual(self.observe(0)["executed_identities"], names)
        self.write("tests/__init__.py", "")
        self.write("tests/helpers.py", "expected = 1")
        self.write("tests/test_first.py", """
            import unittest, app
            from .helpers import expected
            class Behavior(unittest.TestCase):
                def test_value(self):
                    self.assertEqual(app.value, expected)
        """)
        self.assertEqual(self.observe(0, report="out.xml")["executed_identities"], names)

    def test_red_green_subtests_keep_one_stable_identity(self):
        self.write("test_count.py", """
            import unittest
            from app import count
            class Example(unittest.TestCase):
                def test_count(self):
                    for n in (0, 1, 2):
                        with self.subTest(n=n):
                            self.assertEqual(count(n), n, 'details\\x00')
        """)
        self.write("app.py", "def count(n): return 1")
        before = self.observe(1, ".")
        self.write("app.py", "def count(n): return n")
        after = self.observe(0, ".", "out.xml")
        test = "test_count.Example:test_count"
        self.assertEqual(before["failed_identities"], [test])
        self.assertIn("details?", before["details"][test])
        common = dict(base="a" * 40, spec_hash="same")
        evidence = acceptance_evidence(
            ["AC"], [{"criterion_id": "AC", "test_id": test, "mode": "new_behavior"}],
            dict(common, head="b" * 40, passed=False, junit=before),
            dict(common, head="c" * 40, passed=True, junit=after))
        self.assertTrue(evidence["passed"])

    def test_skip_and_expected_failure_do_not_count_as_executed(self):
        self.write("tests/test_cases.py", """
            import unittest
            class Cases(unittest.TestCase):
                def test_skip(self):
                    self.skipTest("skip")
                @unittest.expectedFailure
                def test_known(self):
                    self.fail()
                @unittest.expectedFailure
                def test_unexpected(self):
                    pass
                def test_exception(self):
                    with self.subTest(n=1):
                        raise RuntimeError("error")
                def test_mixed(self):
                    with self.subTest(n=1):
                        self.skipTest("skip")
                    with self.subTest(n=2):
                        self.fail()
                    with self.subTest(n=3):
                        self.skipTest("skip")
        """)
        observed = self.observe(1)
        self.assertEqual(observed["skipped_identities"],
                         ["test_cases.Cases:test_known", "test_cases.Cases:test_skip"])
        self.assertEqual(observed["error_identities"],
                         ["test_cases.Cases:test_exception", "test_cases.Cases:test_unexpected"])
        self.assertEqual(observed["failed_identities"], ["test_cases.Cases:test_mixed"])
        self.assertEqual(len(observed["executed_identities"]), 3)

    def test_discovery_and_fixture_errors_are_not_negative_controls(self):
        self.assertEqual(self.observe(1)["executed_identities"], [])
        self.write("tests/test_import.py", "raise ImportError('broken module')")
        self.write("tests/test_class.py", """
            import unittest
            class Broken(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise AssertionError("broken fixture")
                def test_unreachable(self):
                    pass
        """)
        observed = self.observe(1, report="out.xml")
        self.assertEqual(observed["errors"], 2)
        self.assertFalse(observed["failed_identities"])

    def test_only_literal_paths_and_fresh_report_files(self):
        for arg in ("", "..", "/absolute", "a/*.xml", "a/../b.xml", ".git/file.xml"):
            with self.subTest(arg=arg):
                with self.assertRaises(Closed):
                    command(arg, "out.xml")
                with self.assertRaises(Closed):
                    command("tests", arg)
        self.write("keep.xml", "original")
        argv = command("tests", "keep.xml")
        self.assertNotEqual(self.runner.command(argv, self.root).returncode, 0)
        self.assertEqual((self.root / "keep.xml").read_text(), "original")
        (self.root / "link").symlink_to(self.root / "tests")
        argv = command("tests", "link/out.xml")
        self.assertNotEqual(self.runner.command(argv, self.root).returncode, 0)
        self.assertFalse((self.root / "tests/out.xml").exists())
