"""Isolated verifier trials and evidence gates with a deterministic local role peer."""
from copy import deepcopy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime import project_checks, project_evidence as evidence
from agent_runtime.contracts import response_schema
from agent_runtime.controller import Controller
from agent_runtime.io import Closed
from agent_runtime.lifecycle import candidate_gate
from agent_runtime.project_probe_runner import preamble, supplement_preamble
from agent_runtime.store import Store
from agent_runtime.unittest_runner import command
from agent_runtime.verification import Verification, junit
import test_project_checks as fixtures
from test_project_cli import IMAGE


class IsolatedChecks(unittest.TestCase):
    def setUp(self):
        self.trial = trial = fixtures.ProjectChecks()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        case = trial.case
        home = case.root / "private"
        home.mkdir(mode=0o700)
        (home / "codex").symlink_to(sys.executable)
        self.enterContext(patch.dict(os.environ, PATH=str(home) + os.pathsep + os.environ["PATH"]))
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.preflight"))
        case.setup = ["init", "--allow", "app.py", "--image", IMAGE,
                      "--codex-home", str(home), "--model-calls", "20"]
        trial.records()
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.answer))
        self.invoke = trial.invoke
        self.observed = []

    def answer(self, payload):
        response = self.trial.reply(payload)
        phase, result = payload["phase"], response["result"]
        if phase == "developer":
            self.assertEqual(payload["retrieval"]["evidence_review"], "v1")
            edit, = result["replacements"]
            edit["content"] = edit["content"].replace("    return n if", (
                "    if n == 33 or n == 34:\n"
                "        raise ValueError('reserved')\n"
                "    return n if"))
        if phase == "tester":
            edit, = result["edits"]
            if "supplement" in payload["retrieval"]["independent_checks"]:
                edit["content"] = (
                    "from app import value\n"
                    "def check_revision(case, variant):\n"
                    "    case.control(value({'n': 32}), 32)\n"
                    "    with case.assertRaises(ValueError):\n"
                    "        value({'n': 33 if variant == 'revision' else 34})\n")
            else:
                edit["content"] = edit["content"].replace("    record = ", (
                    "    invalid = {'nested': [3], 'ownership': {}, 'discriminator': None,\n"
                    "               'printable': 'three', 'unresolved': []}\n"
                    "    if variant in invalid:\n"
                    "        case.control(value({'n': 3}), 3)\n"
                    "        case.assertIsNone(value({'n': invalid[variant]}))\n"
                    "        return\n"
                    "    record = "))
        if phase in ("reviewer", "architect_accept"):
            check = payload["retrieval"]["independent_checks"]
            result["checked_probes"] = [row["ref"] for row in check["observed"]]
            guard, = check["guard_checks"]
            self.observed.append((phase, guard["status"]))
            if guard["status"] == "survived":
                result["guard_assessments"] = [dict(id=guard["id"], status="gap", test_id="",
                    reason="Exercise both reserved values without an inconsistent total.")]
        return response

    def start(self):
        _, head, policy, goal, _ = self.trial.project.inputs("Return two by default. Reject reserved 33 and 34.")
        engine = self.trial.project.start(policy, goal, head)
        self.root = engine.root
        for _ in range(20):
            engine = Controller(self.root)
            state = engine.tick()
            self.assertEqual(state["status"], "RUNNING", engine.state.get("reason"))
            if "guard_checks" in engine.task:
                self.assertEqual(state["phase"], "independent_verify")
                return engine
        self.fail("Guard trial did not begin")

    def test_guard_lost_during_commit_creation_prevents_the_ref_update(self):
        self.start()
        self.invoke("resume", expected=2)
        self.invoke("approve", answer="approve")
        engine = Controller(self.root)
        commit = engine.repo._commit_tree
        guard = engine.task["guard_checks"][0]
        path = self.root / "receipts" / (guard["receipt"] + ".json")

        def lose_guard(*args, **kwargs):
            result = commit(*args, **kwargs)
            path.rename(path.with_suffix(".offline"))
            return result

        with patch.object(engine.repo, "_commit_tree", side_effect=lose_guard):
            engine.tick()
        self.assertTrue(engine.state["paused"])
        self.assertEqual(engine.state["pending"]["kind"], "merge")
        self.assertEqual(engine.repo.resolve(engine.repo.branch), engine.task["base"])

    def test_interrupted_measurement_recovers_without_reexecution_and_repairs_only_the_gap(self):
        engine = self.start()
        self.assertEqual(engine.task["guard_checks"], [])
        before = engine.state["model_calls"]
        head = engine.task["head"]
        original = engine.repo.read(head, "app.py")

        def crash(_):
            raise KeyboardInterrupt

        engine.store.after_receipt = crash
        with self.assertRaises(KeyboardInterrupt):
            engine.tick()
        pending = Store(self.root).state["pending"]
        self.assertEqual(pending["kind"], "guard-check")
        with patch.object(Verification, "observe", side_effect=AssertionError("receipt replay executed again")):
            resumed = Controller(self.root)
            self.assertEqual(resumed.tick()["phase"], "reviewer")
        self.assertEqual(resumed.task["guard_checks"][0]["receipt"], pending["id"])
        self.assertEqual(resumed.state["model_calls"], before)
        self.assertEqual(resumed.repo.read(head, "app.py"), original)
        result = self.invoke("resume", expected=2)
        self.assertIn("NEEDS_DECISION", result)
        state = self.trial.state()
        task = state["task"]
        self.assertEqual((task["repairs"], task["test_repairs"]), (0, 1))
        self.assertEqual(self.trial.observed.count("developer"), 1)
        self.assertEqual(state["model_calls"], len(self.trial.observed))
        self.assertEqual(self.observed, [("reviewer", "survived"), ("reviewer", "detected"),
                                         ("architect_accept", "detected")])
        self.assertEqual(len(task["guard_checks"][0]["failed"]), 2)
        self.assertEqual(len(task["frozen_tests"]["edits"]), 2)
        self.assertEqual(task["frozen_tests"]["edits"][0]["content"], self.trial.primary)
        self.assertIn("Guard checks | isolated alternatives 1", self.invoke("diff"))
        self.assertIn("detected 1 | survived 0 | inconclusive 0", self.invoke("status"))
        expected = [r["test_id"] for r in task["frozen_tests"]["checks"]]
        for role in ("reviewer", "architect_accept"):
            self.assertEqual(task["role_results"][role]["checked_probes"], expected)
        self.assertNotEqual(head, task["head"])
        self.assertEqual(engine.repo.read(task["head"], "app.py"), original)
        current = Controller(self.root)
        evidence.require(current)
        row, = current.task["guard_checks"]
        with patch.dict(row, receipt=pending["id"]), self.assertRaises(Closed):
            evidence.require(current)
        with patch.dict(row, failed=[]), self.assertRaises(Closed):
            evidence.require(current)
        with patch.dict(current.task, guard_checks=[]), self.assertRaises(Closed):
            evidence.require(current)
        with patch.dict(current.task, acceptance={}), self.assertRaises(Closed):
            candidate_gate(current)
        self.assertNotIn("merge_sha", task)
        self.invoke("approve", answer="approve")
        self.invoke("resume")
        self.assertEqual(self.trial.state()["status"], "COMPLETED")
        self.assertIn("Guard checks | isolated alternatives 1", self.invoke("diff", "--run-id", state["run_id"]))

    def test_incomplete_review_reopens_only_independent_coverage(self):
        engine = self.start()
        self.assertEqual(engine.tick()["phase"], "reviewer")
        head = engine.task["head"]
        calls = engine.state["model_calls"]

        def incomplete(payload):
            response = self.answer(payload)
            response["result"]["guard_assessments"] = []
            return response

        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=incomplete):
            state = engine.tick()
        self.assertEqual((state["status"], state["phase"]), ("RUNNING", "tester"))
        self.assertEqual(state["model_calls"], calls + 1)
        self.assertEqual((engine.task["head"], engine.task["repairs"], engine.task["test_repairs"]), (head, 0, 1))
        self.assertIn("Review did not establish coverage", engine.task["supplement"]["reason"])
        self.assertNotIn("approval", engine.task)


class GuardContracts(unittest.TestCase):
    def setUp(self):
        self.result = dict(head="a", base="b", spec_hash="c", passed=True, commands=[{"exit_code": 0}],
                           junit=dict(executed_identities=["original", "new"], failed_identities=[],
                                      skipped_identities=[], error_identities=[]))
        self.task = dict(candidate_evidence=deepcopy(self.result),
                         frozen_tests={"bindings": [{"test_id": "new"}]}, guard_checks=[
                             dict(path="m.py", line=3, status="survived", failed=[], receipt="r")])

    def test_unrelated_failures_changed_suite_and_errors_are_inconclusive(self):
        self.assertEqual(evidence.classify(self.task, self.result), ("survived", []))
        self.result.update(passed=False, commands=[{"exit_code": 1}])
        self.result["junit"]["failed_identities"] = ["new"]
        self.assertEqual(evidence.classify(self.task, self.result), ("detected", ["new"]))
        for fields in (dict(failed_identities=["original"]), dict(error_identities=["original"]),
                       dict(executed_identities=["new"]), dict(executed_identities=["new", "new"]),
                       dict(executed_identities=["new", "original", "unbound"])):
            result = dict(self.result, junit={**self.result["junit"], **fields})
            self.assertEqual(evidence.classify(self.task, result), ("inconclusive", []))
        for bad in (dict(self.result, base="other"), dict(self.result, commands=[{"exit_code": 137}]),
                    dict(verification_error="JUNIT_INVALID")):
            self.assertEqual(evidence.classify(self.task, bad), ("inconclusive", []))

    def test_a_failed_control_does_not_demonstrate_guard_detection(self):
        self.task["frozen_tests"]["checks"] = [dict(variant="revision", test_id="new")]
        self.result.update(passed=False, commands=[{"exit_code": 1}])
        self.result["junit"]["failed_identities"] = ["new"]
        self.assertEqual(evidence.classify(self.task, self.result), ("inconclusive", []))
        self.result["junit"]["paired_failures"] = ["new"]
        self.assertEqual(evidence.classify(self.task, self.result), ("detected", ["new"]))

    def test_unittest_reports_only_post_control_failures_across_modules(self):
        policy = dict(project_workflow={"evidence_review": "v1"}, test_paths=["tests/test_first.py"])
        argv = command("tests", "out.xml")
        self.assertLessEqual(len(argv[2]), 4000)
        for package in (False, True):
            with self.subTest(package=package), tempfile.TemporaryDirectory() as root:
                tests = Path(root) / "tests"
                tests.mkdir()
                if package:
                    (tests / "__init__.py").touch()
                (tests / "test_first.py").write_text(preamble(policy) + "    pass\n")
                (tests / "test_second.py").write_text(
                    "def check(case, variant):\n"
                    "    case.control(int(variant == 'revision'), 1)\n"
                    "    case.assertEqual(0, 1)\n"
                    + supplement_preamble(policy)
                    + "    def test_revision(self): self._run_probe(check, 'revision')\n"
                    + "    def test_neighbor(self): self._run_probe(check, 'neighbor')\n")
                run = subprocess.run([sys.executable, *argv[1:]], cwd=root, capture_output=True, timeout=15)
                self.assertEqual(run.returncode, 1, run.stderr)
                measured = junit(Path(root), ["out.xml"])
                self.assertEqual(measured["assertion_failures"], 2)
                self.assertEqual(measured["paired_failures"], ["test_second.AgentctlNegativeControls:test_revision"])

    def test_survivor_needs_explicit_resolution_and_a_real_binding(self):
        row = dict(id="G1", test_id="new", reason="A later guard rejects the same input.", status="covered")
        evidence.validate_assessments(self.task, [row])
        for bad in ([], [row, row], [dict(row, id="G2")], [dict(row, reason=" ")],
                    [dict(row, test_id="original")], [dict(row, status="gap")]):
            with self.assertRaises(Closed):
                evidence.validate_assessments(self.task, bad)

    def test_omission_duplicate_and_unbound_coverage_are_actionable_but_never_approved(self):
        row = dict(id="G1", test_id="new", reason="Later validation", status="covered")
        for rows in ([], [row, row], [dict(row, reason=" ")], [dict(row, test_id="other")]):
            raw = dict(verdict="ready", guard_assessments=rows, checked_probes=[], findings=[])
            routed = evidence.review(self.task, raw)
            self.assertEqual(raw["findings"], [])
            self.assertEqual(routed["findings"][0]["kind"], "testing")
            self.assertIn("m.py:3", routed["findings"][0]["description"])
            with self.assertRaises(Closed):
                evidence.validate_assessments(self.task, routed["guard_assessments"])

    def test_large_suites_fit_both_contracts_and_impossible_suites_stop_before_dispatch(self):
        workflow = dict(independent_checks="unittest/v1", evidence_review="v1", quality_control="v2",
                        architect_consultation="v1")
        task = dict(check_boundaries={"architect": "stored"})
        criteria = [dict(id=str(n), kind="behavior") for n in range(19)]
        state = dict(policy=dict(project_workflow=workflow, test_paths=["tests/test_first.py"]),
                     goal={"items": [dict(acceptance=criteria)]}, task=task)
        tester = dict(phase="tester", sources={})
        project_checks.add_contract(state, tester)
        self.assertEqual(response_schema(tester)["properties"]["probes"]["maxItems"], 38)
        criteria.append(dict(id="extra", kind="behavior"))
        with self.assertRaisesRegex(Closed, "260 test bindings"):
            project_checks.add_contract(state, dict(phase="tester", sources={}))
        task["frozen_tests"] = dict(checks=[dict(test_id=str(i)) for i in range(132)])
        reviewer = dict(phase="reviewer", sources={})
        project_checks.add_contract(state, reviewer)
        self.assertEqual(response_schema(reviewer)["properties"]["checked_probes"]["maxItems"], 132)

    def test_successful_control_and_subsequent_assertion_are_both_required(self):
        namespace = {}
        # Static controller-owned template, never text returned by a provider.
        exec(preamble({"project_workflow": {"evidence_review": "v1"}}) + "    pass\n", namespace)
        case = namespace["AgentctlNegativeControls"]()
        for variant in ("nested", "ownership", "discriminator", "printable", "unresolved", "revision", "neighbor"):
            with self.subTest(variant=variant):
                with self.assertRaises(RuntimeError):
                    case._run_probe(lambda c, v: c.assertTrue(True), variant)
                with self.assertRaises(RuntimeError):
                    case._run_probe(lambda c, v: (c.assertTrue(True), c.control(1, 1)), variant)
                with self.assertRaises(case.failureException):
                    case._run_probe(lambda c, v: c.control(1, 2), variant)
                case._run_probe(lambda c, v: (c.control(1, 1), c.assertTrue(True)), variant)
