"""Offline checks for V8. Model programs and product checkouts never run here."""
from contextlib import nullcontext
from copy import deepcopy
import itertools
import json
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agent_runtime.verification import ObservationRejected, junit
from experiments.v8 import checks, common, probes
from runtime_support import ROOT, build_product


def specification(n=1):
    return dict(verdict="ready", invariant="Return the sum of all items.",
                semantic="Compare the observed count to the actual sum.",
                program="from agent_runtime import count\ndef observe(case): return count(case)",
                control_input="[0]", test_input=json.dumps([n]), control_expected='{"n":0}',
                test_expected=json.dumps({"n": n}), prediction=json.dumps({"n": -n}))


def readings(n):
    return [{"value": {"n": n}, "calls": ["agent_runtime.example"]} for _ in range(2)]


class ProbeTests(unittest.TestCase):
    def test_seeded_classification_distinguishes_target_prediction_and_third_outcome(self):
        rng = random.Random(862)
        for _ in range(64):
            n = rng.randint(1, 10**12)
            spec = specification(n)
            self.assertIsNone(probes.validate_probe(spec))
            for actual, expected in ((n, "CONTRADICTED"), (-n, "CONFIRMED"), (n + 1, "UNVERIFIED")):
                data = {"control": readings(0), "test": readings(actual)}
                self.assertEqual(probes.classify(spec, data), expected)

    def test_each_of_four_observations_is_essential(self):
        spec = specification()
        initial = {"control": readings(0), "test": readings(-1)}
        changes = [{"calls": []}, {"error": "timeout"}, {"value": {"n": 123}},
                   {"value": {"n": False}}]
        for kind, i, mutation in itertools.product(initial, range(2), changes):
            with self.subTest(kind=kind, i=i, mutation=mutation):
                data = deepcopy(initial)
                data[kind][i].update(mutation)
                self.assertEqual(probes.classify(spec, data), "UNVERIFIED")
        for changed in ({}, {"control": readings(1)}, {"test": readings(-1)[:1]},
                        {"test": readings(-1) * 2}, {"extra": []}):
            self.assertEqual(probes.classify(spec, initial | changed if changed else {}), "UNVERIFIED")
        self.assertEqual(probes.classify(spec | {"verdict": "blocked"}, initial), "UNVERIFIED")

    def test_probe_validation_requires_distinct_inputs_and_substantive_semantic_difference(self):
        spec = specification()
        faults = [
            {"test_input": "[ 0 ]"}, {"control_expected": "{}"}, {"invariant": " "},
            {"test_input": "NaN"}, {"control_input": '{"a":1,"a":2}'},
            {"test_expected": '{"status":"pass","ok":true}'},
            {"test_expected": '{"n":-1,"changed":true}'}, {"prediction": spec["test_expected"]},
            {"program": "def observe(case): return case"}, {"program": "x" * 32000 + spec["program"]},
        ]
        for change in faults:
            with self.subTest(field=next(iter(change))):
                self.assertTrue(probes.validate_probe(spec | change))
        self.assertTrue(probes.changed_fact({"counts": [0, 7]}, {"counts": [0, 5]}))
        self.assertFalse(probes.changed_fact({"counts": [0, True]}, {"counts": [0, False]}))

    def test_observer_accepts_only_bounded_structured_successes(self):
        runner, repo = Mock(), Mock()
        repo.snapshot.side_effect = lambda revision: nullcontext(Path("/unused"))

        def observed(stdout=b"", code=0, stderr=b""):
            runner.command.return_value = SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)
            return probes.observe_once(runner, repo, common.BASE, specification(), "test")

        valid = readings(-1)[0]
        self.assertEqual(observed(json.dumps(valid).encode()), valid)
        for data in (b"", b"bad", b"[]", b'{"value":0,"calls":[]}', b'{"value":1,"calls":[1]}',
                     b'{"value":1,"value":2,"calls":["cli"]}', b'{"value":1e999,"calls":["cli"]}',
                     json.dumps({"calls": ["cli"], "value": "x" * 1800}).encode(), b"x" * 5000):
            self.assertIn("error", observed(data))
        self.assertIn("error", observed(code=1))
        self.assertIn("error", observed(stderr=b"warning"))
        for code in (125, 126, 127):
            with self.assertRaises(SystemExit):
                observed(code=code)
        runner.command.side_effect = ObservationRejected("timed out")
        self.assertIn("error", observed())

    def test_no_host_fallback_or_execution_for_blocked_probe(self):
        trial = SimpleNamespace(policy={"execution": {"kind": "trusted-local"}})
        with patch("agent_runtime.verification.Verification.command") as dispatch:
            with self.assertRaises(SystemExit):
                probes.run_probe(trial, None, common.BASE, "case", specification())
            with self.assertRaises(SystemExit):
                checks.isolated(trial, None, common.BASE, checks.HOLDOUT, "seed")
            result = probes.run_probe(trial, None, common.BASE, "case", {"verdict": "blocked"})
            self.assertEqual(result["status"], "UNVERIFIED")
            dispatch.assert_not_called()

    def test_holdout_requires_every_independent_boolean(self):
        trial = SimpleNamespace(meta={"seed": "seed"})
        flags = {k: True for k in checks.CHECKS}
        with patch.object(checks, "isolated") as isolated:
            for key in sorted(flags):
                measured = flags | {key: False}
                isolated.return_value = json.dumps(measured)
                self.assertEqual(checks.measure(trial, None, common.BASE), measured)
                isolated.assert_called_with(trial, None, common.BASE, checks.HOLDOUT, "seed")
                for bad in (flags | {key: 1}, {k: True for k in flags if k != key}, flags | {"extra": True}):
                    isolated.return_value = json.dumps(bad)
                    with self.assertRaises(SystemExit):
                        checks.measure(trial, None, common.BASE)


class NamespaceTests(unittest.TestCase):
    """The runner subprocess sees only fixed, test-owned unittest fixtures."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "product"
        build_product(self.root)
        self.tests = self.root / "tests"
        (self.tests / "test_v4_usage_roles.py").write_text(
            "import unittest\nclass V4(unittest.TestCase):\n    def test_roles(self): pass\n")
        (self.tests / "test_v5_1_consumed_receipt_consistency.py").write_text(
            "import unittest\nclass V5(unittest.TestCase):\n    def test_receipt(self): pass\n")
        common.git(self.root, "add", "tests")
        self.new = self.root / (common.test_prefix("TASK-1") + "generated.py")

    def test_only_exact_tracked_namespace_blocks_prepare(self):
        common.check_test_scope(self.root)
        self.new.write_text("# existing V8 test\n")
        common.check_test_scope(self.root)
        common.git(self.root, "add", "tests")
        with self.assertRaisesRegex(SystemExit, "1 tracked"):
            common.check_test_scope(self.root)
        self.assertEqual(self.new.read_text(), "# existing V8 test\n")
        for invalid in ("TASK-0", "TASK-01", "TASK-1/../", "X-1"):
            with self.assertRaises(SystemExit):
                common.test_prefix(invalid)

    def test_runner_retains_historical_tests_and_reports_new_failures(self):
        reporter = Path("agent_pilot/product/tools/test.py")
        (self.root / reporter.parent).mkdir(parents=True)
        shutil.copyfile(ROOT / reporter, self.root / reporter)
        for name in ("usage", "workflow", "control", "execution", "verification"):
            (self.tests / f"test_{name}_core.py").touch()
        (self.tests / "test_unrelated.py").write_text("raise RuntimeError('outside scope')\n")

        def execute():
            result = subprocess.run([sys.executable, "-B", "-S", "-c", checks.RUNNER],
                                    cwd=self.root, capture_output=True, timeout=15)
            self.assertFalse(result.stderr, result.stderr)
            return result.returncode, junit(self.root, ["results/codex49-v8.xml"])

        code, before = execute()
        self.assertEqual(code, 0)
        self.assertEqual(before["executed_identities"], ["V4:test_roles", "V5:test_receipt"])
        self.new.write_text(
            "import unittest\nclass V8(unittest.TestCase):\n    def test_regression(self): self.fail()\n")
        code, after = execute()
        self.assertEqual(code, 1)
        self.assertEqual(after["executed_identities"], before["executed_identities"] + ["V8:test_regression"])
        self.assertEqual(after["failed_identities"], ["V8:test_regression"])
        self.assertFalse(after["error_identities"])
