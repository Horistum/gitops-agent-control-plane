"""Generate and execute the project data matrix on small disposable products."""
from copy import deepcopy
from pathlib import Path
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

from agent_runtime import project_checks as checks
from agent_runtime.io import Closed
from agent_runtime.project_probe_runner import PREAMBLE, preamble
from agent_runtime.reasoning import provider_request
from agent_runtime.unittest_runner import command
from control_plane_core import fingerprint
from control_plane_core.schema import SchemaValidationError, validate_instance


MATRIX = ["missing", "wrong_type", "invalid_value", "duplicate", "conflict", "compatible"]

TESTS = '''import unittest
from app import count


class Positive(unittest.TestCase):
    def test_count(self):
        self.assertEqual(count([{"id": 1, "state": "open"}, {"id": 2, "state": "open"}]), 2)


def check_empty(case, variant):
    case.assertEqual(count([]), 0)


def check_rows(case, variant):
    first = {"id": 1, "state": "open"}
    changed = {
        "missing": [{}],
        "wrong_type": [{"id": True}],
        "invalid_value": [dict(first, state="PRIVATE")],
        "duplicate": [first, dict(first)],
        "conflict": [first, {"id": 2, "parent": 3}],
        "compatible": [{"id": 1}],
    }[variant]
    case.assertEqual(count(changed), 1 if variant == "compatible" else None)
'''

PRODUCT = '''def count(entries):
    seen = set()
    for entry in entries:
        key = entry.get("id")
        if type(key) is not int or entry.get("state", "open") != "open":
            return None
        if key in seen:
            return None
        if "parent" in entry and entry["parent"] not in seen:
            return None
        seen.add(key)
    return len(entries)
'''


def execute(case, tests, product, expected_exit):
    """Use public unittest discovery, including the bundled result classifier."""
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "tests/test_reads.py"
        path.parent.mkdir()
        path.write_text(tests)
        (path.parent.parent / "app.py").write_text(product)
        run = subprocess.run(command("tests", "results.xml"), cwd=root, capture_output=True,
                             text=True, timeout=30)
        case.assertEqual(run.returncode, expected_exit, run.stderr)
        rows = ET.parse(Path(root) / "results.xml").getroot().findall("testcase")
    return {row.get("classname") + ":" + row.get("name"): row[0].tag if len(row) else "pass"
            for row in rows}


class QualityProbes(unittest.TestCase):
    def setUp(self):
        self.policy = {"limits": {"edit_bytes": 100000}, "test_paths": [
            "tests/test_reads.py", "tests/test_more.py", "tests/test_final.py"],
            "project_workflow": {"independent_checks": checks.VERSION,
                                 "architect_consultation": "v1", "quality_control": "v2"}}
        self.criteria = [dict(id="AC-1", kind="behavior")]
        self.task = dict(check_boundaries={"test_design": "stored"})
        self.state = dict(policy=self.policy, task=self.task, goal={"items": [{"acceptance": self.criteria}]})
        self.proposal = dict(
            edits=[dict(path="tests/test_reads.py", content=TESTS, expected_sha256="", delete=False)],
            bindings=[dict(criterion_id="AC-1", test_id="test_reads.Positive:test_count", mode="new_behavior")],
            probes=[dict(criterion_id="AC-1", helper="check_empty", kind="boundary", base_failures=["boundary"]),
                    dict(criterion_id="AC-1", helper="check_rows", kind="malformed", base_failures=MATRIX[:-1])])

    def assemble(self, proposal=None):
        result = checks.assemble(self.policy, self.task, self.criteria, proposal or self.proposal)
        result["hash"] = fingerprint(result["edits"])
        return result

    def request(self, role="tester"):
        payload = dict(phase=role)
        checks.add_contract(self.state, payload)
        return provider_request(payload)

    def test_late_data_classification_and_missing_feature_allow_all_six_failures(self):
        for boundary in ("internal", "stored", "external"):
            self.task["check_boundaries"]["test_design"] = boundary
            request = self.request()
            check = request["input"]["retrieval"]["independent_checks"]
            self.assertEqual(check["malformed_variants"], MATRIX)
            self.assertEqual("additional_if_data" in check, boundary == "internal")
            schema = request["output_schema"]["properties"]["probes"]
            probe = dict(self.proposal["probes"][1], base_failures=MATRIX)
            validate_instance([probe], schema)
            for invalid in (["revision"], MATRIX + ["boundary"]):
                with self.assertRaises(SchemaValidationError):
                    validate_instance([dict(probe, base_failures=invalid)], schema)
        self.assertEqual(len(self.assemble()["checks"]), 7)

    def test_legacy_wire_format_and_runner_stay_unchanged(self):
        self.policy["project_workflow"].pop("quality_control")
        self.policy["test_paths"].pop()
        request = self.request()
        self.assertEqual(preamble(self.policy), PREAMBLE)
        self.assertNotIn("malformed_variants", request["instructions"])
        schema = request["output_schema"]["properties"]["probes"]["items"]["properties"]["base_failures"]
        self.assertEqual(schema["maxItems"], 3)
        self.assertEqual(schema["items"]["enum"], ["boundary", *MATRIX[:3], "revision"])
        self.proposal["probes"][1]["base_failures"] = MATRIX[:3]
        self.assertEqual([row["variant"] for row in self.assemble()["checks"]], ["boundary", *MATRIX[:3]])

    def test_revision_and_late_boundary_share_one_request_without_repeating_the_matrix(self):
        self.state["goal"]["items"][0]["description"] = "Read records."
        for boundary in ("internal", "stored"):
            self.task["check_boundaries"]["test_design"] = boundary
            proposal = deepcopy(self.proposal)
            if boundary == "internal":
                proposal["probes"].pop()
                proposal["edits"][0]["content"] = TESTS.partition("def check_rows")[0]
            task = dict(check_boundaries={"reviewer": "stored"}, frozen_tests=self.assemble(proposal))
            self.state["task"] = task
            checks.request_extension(self.policy, task, "New counterexample", ["AC-1"])
            payload = dict(phase="tester", goal=self.state["goal"])
            checks.add_contract(self.state, payload)
            request = provider_request(payload)
            check = payload["retrieval"]["independent_checks"]
            probes = request["output_schema"]["properties"]["probes"]
            revision = dict(criterion_id="AC-1", kind="revision", helper="check_gap",
                            base_failures=["revision", "neighbor"])
            validate_instance([revision], probes)
            if boundary == "internal":
                self.assertEqual(check["malformed_variants"], MATRIX)
                validate_instance([revision, self.proposal["probes"][1]], probes)
            else:
                self.assertNotIn("malformed_variants", check)
                self.assertNotIn("malformed_variants", request["instructions"])
                with self.assertRaises(SchemaValidationError):
                    validate_instance([self.proposal["probes"][1]], probes)

    def test_reject_constant_and_label_only_checks_before_applying_edits(self):
        for expression in ("case.assertEqual(0, 0)", "case.assertTrue(variant)", "case.assertIn(variant, ['a'])"):
            self.proposal["edits"][0]["content"] = TESTS.replace("case.assertEqual(count([]), 0)", expression)
            with self.subTest(expression=expression), self.assertRaisesRegex(Closed, "public result"):
                self.assemble()

    def test_generated_cases_distinguish_base_and_separate_regressions_and_retain_review_ids(self):
        suite = self.task["frozen_tests"] = self.assemble()
        module = suite["edits"][0]["content"]
        ids = {row["variant"]: row["test_id"] for row in suite["checks"]}
        self.assertEqual(list(ids), ["boundary", *MATRIX])
        base = execute(self, module, "def count(entries): return 1", 1)
        good = execute(self, module, PRODUCT, 0)
        expected = {row["test_id"]: "failure" if row["mode"] == "new_behavior" else "pass"
                    for row in suite["bindings"]}
        self.assertEqual(base, expected)
        self.assertEqual(good, dict.fromkeys(expected, "pass"))
        for old, new, missed in (
                ('entry.get("state", "open") != "open"', 'False', "invalid_value"),
                ('if key in seen:', 'if False:', "duplicate"),
                ('entry["parent"] not in seen', 'False', "conflict"),
                ('entry.get("state", "open")', 'entry.get("state")', "compatible")):
            with self.subTest(missed=missed):
                broken = execute(self, module, PRODUCT.replace(old, new), 1)
                self.assertEqual(broken, {**good, ids[missed]: "failure"})
        self.task["independent_baseline"] = dict(junit=dict(executed_identities=list(base),
            failed_identities=[key for key, status in base.items() if status == "failure"]))
        passed = dict(passed=True, junit=dict(executed_identities=list(good), failed_identities=[]))
        checks.check_observations(self.task, self.criteria, passed, policy=self.policy)
        review = self.request("reviewer")
        observed = review["input"]["retrieval"]["independent_checks"]["observed"]
        self.assertEqual(observed, suite["checks"])
        self.assertTrue(checks.reviewed(self.task, dict(checked_probes=list(ids.values()))))
        for variant in MATRIX:
            missing = [key for name, key in ids.items() if name != variant]
            self.assertFalse(checks.reviewed(self.task, dict(checked_probes=missing)))
            partial = deepcopy(passed)
            partial["junit"]["executed_identities"].remove(ids[variant])
            with self.assertRaisesRegex(Closed, "did not execute"):
                checks.check_observations(self.task, self.criteria, partial, policy=self.policy)

    def test_product_assertion_after_a_passing_probe_is_an_error_not_red_evidence(self):
        source = """
def check(case, variant):
    case.assertTrue(variant)
    if variant == "product":
        raise AssertionError("product failed")
    if variant == "subtest":
        with case.subTest():
            raise AssertionError("fixture failed")
    elif variant == "negative":
        with case.assertRaises(ValueError):
            int("1")
    else:
        case.assertEqual(variant, "wrong")
"""
        expected = {"product": "error", "subtest": "error", "negative": "failure", "positive": "failure"}
        methods = [f"    def test_{v}(self):\n        self._run_probe(check, {v!r})" for v in expected]
        module = "\n\n".join([source, preamble(self.policy), *methods])
        rows = execute(self, module, "", 1)
        self.assertEqual(rows, {"test_reads.AgentctlNegativeControls:test_" + v: status
                                for v, status in expected.items()})
