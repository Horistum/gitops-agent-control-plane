"""Focused selections gain regression checks before the first model call."""
import unittest
from unittest.mock import patch

from agent_runtime.io import atomic_json, read_json
from agent_runtime.store import Store
from agent_runtime.unittest_runner import command
import test_project_cli as fixtures


class RelatedTests(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.ProjectTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.isolated_test_peer()
        self.invoke = case.invoke
        self.setup = [*case.setup, "--test-pattern", "test_base.py"]

    def commit(self, files):
        for path, content in files.items():
            target = self.case.product / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        self.case.git("add", ".")
        self.case.git("commit", "-qm", "Product tests")

    def related(self):
        *_, plan = self.case.project.inputs("Return two")
        return plan["related_tests"]

    def test_exact_paths_from_direct_imports_name_and_package_without_speculative_execution(self):
        self.commit({
            "src/stock/lookup.py": "def available(): return True\n",
            "src/stock/private.py": "local = 0\n",
            "tests/test_lookup.py": "# test by name alone\n",
            "tests/test_other.py": "from stock import (lookup as items,)\n",
            "tests/nested/__init__.py": "",
            "tests/nested/test_extra.py": "import stock.lookup as items\n",
            "tests/test_extra.py": "# import stock.lookup\nraise RuntimeError('unrelated')\n",
            "tests/test_doc.py": "'from app import value'\nraise RuntimeError('unrelated')\n",
            "tests/test_private.py": "from stock import private\nraise RuntimeError('protected')\n",
            "tests/plain/test_hidden.py": "import stock.lookup\n",
            "tests/test_import.py": "import app\nraise AssertionError('must never import on host')\n",
        })
        self.invoke(*self.setup, "--allow", "src", "--protect", "src/stock/private.py")
        paths = ["tests/nested/test_extra.py", "tests/test_import.py", "tests/test_lookup.py", "tests/test_other.py"]
        self.assertEqual(self.related(), paths)
        text = self.invoke("run", "Return two", "--dry-run")
        for name in paths:
            self.assertIn(name, text)
        self.case.git("rm", "tests/test_import.py")
        self.case.git("commit", "-qm", "Remove test")
        self.assertEqual(self.related(), [p for p in paths if p != "tests/test_import.py"])
        self.assertIn("Original tests 1 | failures 0 | errors 0", self.invoke("doctor"))

    def test_broken_related_test_stops_before_generation_and_opt_out_is_explicit(self):
        self.commit({"tests/test_app.py": "raise ImportError('broken dependency')\n"})
        self.invoke(*self.setup)
        with patch("agent_runtime.reasoning.Reasoning.execute") as dispatch:
            text = self.invoke("run", "Return two", answer="run", expected=2)
            self.assertIn("errors 1", text)
            self.assertIn("tests/test_app.py", text)
            self.assertFalse(self.case.project.current.exists())
            dispatch.assert_not_called()
        self.invoke(*self.setup, "--replace", "--no-related-tests")
        self.assertIsNone(self.related())
        self.assertIn("Original tests 1 | failures 0 | errors 0", self.invoke("doctor"))
        settings = read_json(self.case.project.settings)
        del settings["related_tests"]
        atomic_json(self.case.project.settings, settings)
        self.assertIsNone(self.related(), "Existing projects retain the original selectors")

    def test_regression_in_one_importing_module_prevents_tester_promotion(self):
        self.commit({"tests/test_contract.py":
                     "import unittest\nfrom app import value\n"
                     "class Contract(unittest.TestCase):\n"
                     "    def test_original(self): self.assertEqual(value(), 1)\n"})
        self.invoke(*self.setup)
        output = self.invoke("run", "Return two", "--review-code", answer="run", expected=2)
        self.assertIn("Original tests 2 | failures 0 | errors 0", output)
        task = Store(self.case.project.root()).state["task"]
        self.assertNotIn("tester", task["role_results"])
        self.assertEqual(task["feedback"][0]["observation"]["junit"]["failed_identities"],
                         ["test_contract.Contract:test_original"])

    def test_scan_overflow_reports_recovery_and_never_partially_selects(self):
        self.commit({"tests/test_unrelated.py": "# comment\n" * 50})
        with patch("agent_runtime.project_regressions.SCAN_BYTES", 128):
            self.assertIn("--no-related-tests", self.invoke(*self.setup, expected=2))
            self.assertFalse(self.case.project.settings.exists())
            self.invoke(*self.setup, "--no-related-tests")
        for name in ("tests/*.py", "other/test_file.py", "tests/../../test.py", "tests/x\ny.py"):
            with self.subTest(path=name), self.assertRaises(RuntimeError):
                command("tests", "results.xml", related=[name])
