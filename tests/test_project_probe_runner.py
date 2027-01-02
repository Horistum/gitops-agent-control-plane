"""Exercise authored fixtures through the real bundled unittest discovery command."""
from pathlib import Path
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

from agent_runtime.project_probe_runner import PREAMBLE
from agent_runtime.unittest_runner import command


class ProbeAssertionTests(unittest.TestCase):
    def observe(self, source, variants, *, expected_exit):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "tests" / "test_probes.py"
            path.parent.mkdir()
            methods = [f"    def test_{v}(self):\n        self._run_probe(check, {v!r})" for v in variants]
            path.write_text("\n\n".join([source, PREAMBLE, *methods]) + "\n")
            run = subprocess.run(command("tests", "results.xml"), cwd=root, capture_output=True,
                                 text=True, timeout=30)
            self.assertEqual(run.returncode, expected_exit, run.stderr)
            suite = ET.parse(Path(root) / "results.xml").getroot()
        rows = {row.get("name"): row for row in suite.findall("testcase")}
        self.assertEqual(set(rows), {"test_" + v for v in variants})
        return rows

    def test_each_input_must_execute_an_assertion(self):
        source = """
def check(case, variant):
    if variant == "missing":
        case.assertEqual(0, 0)
    if variant == "wrong_type":
        case.assertRaises(TypeError)
"""
        rows = self.observe(source, ["missing", "wrong_type", "invalid_value"], expected_exit=1)
        self.assertFalse(len(rows["test_missing"]))
        for variant in ("wrong_type", "invalid_value"):
            error, = rows["test_" + variant]
            self.assertEqual(error.tag, "error")
            self.assertIn("Missing case.assert* for probe variant " + variant, error.text)

    def test_one_or_more_assertions_and_exception_contexts(self):
        source = """
def check(case, variant):
    if variant == "one":
        case.assertEqual(0, 0)
    elif variant == "many":
        case.assertEqual(1, 1)
        case.assertIn("a", "cat")
    elif variant == "callable":
        case.assertRaises(ValueError, int, "invalid")
    else:
        with case.assertRaises(ValueError) as caught:
            int("invalid")
        if not isinstance(caught.exception, ValueError):
            raise RuntimeError("The exception context was lost")
"""
        rows = self.observe(source, ["one", "many", "callable", "context"], expected_exit=0)
        self.assertTrue(all(len(row) == 0 for row in rows.values()))

    def test_assertion_failures_stay_failures_including_subtests_and_contexts(self):
        source = """
def check(case, variant):
    if variant == "one":
        case.assertEqual(1, 2)
    elif variant == "subtest":
        with case.subTest(key=1):
            case.assertEqual(1, 2)
    else:
        with case.assertRaises(ValueError):
            int("1")
"""
        rows = self.observe(source, ["one", "subtest", "context"], expected_exit=1)
        for row in rows.values():
            failure, = row
            self.assertEqual(failure.tag, "failure")

    def test_product_assertion_before_the_oracle_is_a_harness_error(self):
        source = """
def check(case, variant):
    raise AssertionError("Fixture or product failure")
"""
        rows = self.observe(source, ["missing"], expected_exit=1)
        error, = rows["test_missing"]
        self.assertEqual(error.tag, "error")
        self.assertIn("Failure before case.assert*", error.text)
