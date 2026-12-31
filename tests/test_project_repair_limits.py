"""Repair allowances are independent, with unchanged evidence and spending gates."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import os
import sys
import unittest
from unittest.mock import patch

from agent_runtime import project_checks, project_consult, project_repairs
from agent_runtime.context import context_limit, role_view
from agent_runtime.io import Closed
from agent_runtime.project_evidence import review
from agent_runtime.project_forecast import print_remaining_forecast
from agent_runtime.supervisor import supervise
import test_project_capacity as budgets
import test_project_checks as fixtures
from test_project_cli import IMAGE


class SeparateRepairs(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = budgets.DeliveryEconomy()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.quality = fixture.fixture
        fixture.engine.item = lambda: fixture.state["goal"]["items"][0]
        self.task, self.policy = fixture.task, fixture.policy
        for check in self.task["frozen_tests"]["checks"]:
            check["test_id"] = "test_first.AgentctlNegativeControls:test_" + check["kind"]
        self.policy["project_workflow"]["evidence_review"] = "v1"
        self.policy["test_paths"].extend(["tests/test_third.py", "tests/test_fourth.py"])

    def test_test_only_and_production_findings_never_borrow_each_others_allowance(self):
        source, proof = "developer", "tester"
        for name, target, sibling in (("testing", proof, source), ("correctness", source, proof)):
            with self.subTest(name=name), patch.dict(self.task):
                for _ in range(2):
                    project_repairs.charge(self.policy, self.task, target)
                self.assertFalse(project_repairs.available(self.policy, self.task, target))
                self.assertTrue(project_repairs.available(self.policy, self.task, sibling))
                self.assertTrue(project_repairs.repaired(self.task))
                self.quality.blocking[0]["kind"] = name
                before = deepcopy(self.fixture.state)
                self.assertFalse(self.quality.refer())
                with self.assertRaisesRegex(Closed, "repair budget"):
                    project_checks.route_gap(self.fixture.engine, self.quality.result,
                                             self.quality.blocking)
                self.assertEqual(self.fixture.state, before)
                self.assertNotIn("supplement", self.task)
                self.assertEqual(self.fixture.ledger.report()["reserved"], 0)

    def test_counter_survives_role_projection_and_invalidates_old_chief_advice(self):
        project_repairs.charge(self.policy, self.task, "tester")
        self.assertTrue(self.quality.refer())
        for role in ("chief_plan", "tester"):
            view = role_view(self.task, role)
            self.assertEqual((view["repairs"], view["test_repairs"]), (0, 1))
        details = context_limit(self.task, self.policy["limits"], "stopped").details
        self.assertEqual((details["test_repairs_used"], details["test_repair_limit"]), (1, 2))
        project_repairs.charge(self.policy, self.task, "tester")
        with self.assertRaisesRegex(Closed, "no longer matches"):
            project_consult._payload(self.fixture.engine)

    def test_isolated_guard_gap_cannot_disappear_in_a_repeated_referral(self):
        project_repairs.charge(self.policy, self.task, "tester")
        self.task["guard_checks"] = [dict(path="app.py", line=3, status="survived", failed=[])]
        raw = dict(summary="Stored checks passed", verdict="ready", findings=[], acceptance_evidence=[],
                   checked_probes=[], guard_assessments=[
                       dict(id="G1", status="gap", test_id="", reason="Missing a foreign link control")])
        self.task["role_results"]["reviewer"] = raw
        effective = review(self.task, raw)
        self.assertTrue(project_consult.quality_referral(self.fixture.engine, "reviewer", effective,
                                                        effective["findings"]))
        self.assertEqual(raw["findings"], [])
        self.assertEqual(project_consult.route_options(self.fixture.state), {"test": "tester"})
        _, _, projected, _ = next(project_consult.recovery_routes(self.fixture.state))
        self.assertIn("foreign link control", projected["task"]["supplement"]["reason"])

    def test_chief_sample_limit_does_not_drop_later_cases_from_the_test_correction(self):
        project_repairs.charge(self.policy, self.task, "tester")
        self.quality.blocking[:] = [dict(kind="testing", severity="medium", description=f"Case {n} " + "x" * 400)
                                    for n in range(8)]
        self.assertTrue(self.quality.refer())
        payload = project_consult._payload(self.fixture.engine)
        referral = payload["retrieval"]["architect_consultation"]
        self.assertEqual(referral["issue"]["more_findings"], 2)
        self.assertEqual(len(referral["issue"]["findings"]), 6)
        self.assertNotIn("supplement_reason", referral["issue"])
        _, _, projected, _ = next(project_consult.recovery_routes(self.fixture.state))
        reason = projected["task"]["supplement"]["reason"]
        self.assertLessEqual(len(reason), 2000)
        for n in range(8):
            self.assertIn(f"Case {n}", reason)

    def test_legacy_policy_and_design_repair_preserve_original_limit(self):
        self.policy["project_workflow"].pop("evidence_review")
        for role in ("tester", "developer"):
            project_repairs.charge(self.policy, self.task, role)
        self.assertNotIn("test_repairs", self.task)
        with self.assertRaisesRegex(Closed, "Bounded repair budget exhausted"):
            project_repairs.charge(self.policy, self.task, "tester")
        self.policy["project_workflow"]["evidence_review"] = "v1"
        self.assertTrue(project_repairs.available(self.policy, self.task, "tester"))
        self.assertFalse(project_repairs.available(self.policy, self.task, "test_design"))
        self.assertFalse(project_repairs.available(self.policy, self.task, "architect"))

    def test_pricing_excludes_developer_on_proof_only_returns_without_doubling_protected_calls(self):
        room = self.fixture.plan("reviewer")
        self.assertEqual((room.repairs, room.test_repairs, room.extra_calls), (2, 2, 11))
        self.assertEqual(room.protected_calls, 7)
        self.task.update(repairs=2)
        proof = self.fixture.plan("reviewer")
        self.assertEqual((proof.repairs, proof.test_repairs, proof.extra_calls), (0, 2, 5))
        self.assertEqual(proof.protected_calls, 5)
        self.assertLess(proof.extra_tokens, room.extra_tokens)
        with redirect_stdout(StringIO()) as out:
            print_remaining_forecast(self.fixture.state, self.fixture.ledger.report(), None)
        self.assertIn("production repairs 0 | test repairs 2", out.getvalue())
        self.task.update(test_repairs=2)
        self.assertEqual(self.fixture.plan("reviewer").extra_calls, 0)
        self.assertEqual(self.fixture.ledger.report()["reserved"], 0)


class RepairIntegration(unittest.TestCase):
    def test_two_test_only_returns_leave_room_for_a_proven_source_fix(self):
        self._exercise(blocked=True)

    def test_initial_mismatch_then_two_distinct_gaps_and_source_fix_no_false_repeats(self):
        self._exercise(blocked=False)

    def _exercise(self, *, blocked):
        from test_project_baseline_repair import baseline_reply

        trial = fixtures.ProjectChecks()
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
        trial.records(review_gap=True)
        advice = []

        def answer(payload):
            phase = payload["phase"]
            if phase == "chief_plan":
                referral = payload["retrieval"]["architect_consultation"]
                routes = referral["routes"]
                self.assertTrue(blocked)
                self.assertEqual(referral["issue"]["kind"], "blocked")
                self.assertIn("passing control", payload["retrieval"]["repair_scope"])
                advice.append(routes)
                decision = "test" if "test" in routes else "fix"
                return dict(result=dict(verdict=decision, summary="Cover the disputed input and a neighbor.",
                                        requested_files=[], risk="low"), usage=dict(input_tokens=200, output_tokens=30))
            response = trial.reply(payload)
            result = response["result"]
            index = trial.observed.count(phase)
            if phase == "developer":
                edit, = result["replacements"]
                content = edit["content"].replace("isinstance(n, int)", "type(n) is int")
                edit["content"] = content if index == 1 else content.replace("n >= 0", "0 <= n <= 255")
            if phase == "tester" and "supplement" not in payload["retrieval"]["independent_checks"]:
                edit, = result["edits"]
                header = "def check_malformed(case, variant):\n"
                edit["content"] = edit["content"].replace(header, header + (
                    "    invalid = {'nested': [3], 'ownership': {}, 'discriminator': None,\n"
                    "               'printable': 'three', 'unresolved': []}\n"
                    "    if variant in invalid:\n"
                    "        case.control(value({'n': 3}), 3)\n"
                    "        case.assertIsNone(value({'n': invalid[variant]}))\n"
                    "        return\n"))
                if not blocked:
                    baseline_reply(payload, result)
            elif phase == "tester":
                index -= int(not blocked)
                edit, = result["edits"]
                edge = {2: "True", 3: "2.5", 4: "256"}[index]
                neighbor = {2: "False", 3: "3.0", 4: "257"}[index]
                edit["content"] = (
                    "from app import value\n"
                    "def check_revision(case, variant):\n"
                    "    case.control(value({'n': 255}), 255)\n"
                    f"    n = {edge} if variant == 'revision' else {neighbor}\n"
                    "    case.assertIsNone(value({'n': n}))\n")
            if (phase, index) in {("architect_accept", 1), ("reviewer", 3)}:
                defect = phase == "reviewer"
                result.update(verdict="blocked" if blocked else "fix",
                              findings=[dict(kind="correctness" if defect else "testing",
                    severity="medium", description="Reject counts above 255." if defect else "Check floats.")])
                result["acceptance_evidence"][0]["status"] = "gap"
            return response

        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=answer))
        args = ("run", "Return two by default. Accept only integer counts from 0 to 255.")
        if blocked:
            out = trial.invoke(*args, answer="run", expected=2)
        else:
            # Use the supervisor in-process to keep the deterministic peer and
            # trusted fixture runner. No human steps between start and review.
            with patch("agent_runtime.project_cli.start_background", return_value=123) as launch:
                trial.invoke(*args, "--background", answer="run")
            root, = launch.call_args.args
            waits = []
            held = supervise(root, max_ticks=90, wait=waits.append)
            self.assertEqual(held["status"], "NEEDS_DECISION")
            self.assertEqual(trial.state()["task"]["resume_phase"], "merge")
            self.assertTrue(waits)
            out = trial.invoke("status")
        self.assertIn("NEEDS_DECISION", out)
        self.assertRegex(out, r"Test repairs +2 / 2")
        self.assertRegex(out, r"Production repairs +1 / 2")
        state = trial.state()
        self.assertEqual(state["policy"]["project_workflow"]["evidence_review"], "v1")
        self.assertEqual(len(state["policy"]["test_paths"]), 5)
        task = state["task"]
        self.assertEqual((task["repairs"], task["test_repairs"]), (1, 2))
        self.assertEqual(trial.observed.count("developer"), 2)
        self.assertEqual(trial.observed.count("tester"), 4 + int(not blocked))
        self.assertLessEqual(state["model_calls"], 20)
        if blocked:
            self.assertEqual(advice[0], {"test": "tester"})
            self.assertIn("fix", advice[1])
            self.assertNotIn("test", advice[1])
        else:
            self.assertEqual(advice, [])
            self.assertEqual(task["baseline_repairs"], 1)
            self.assertRegex(out, r"Initial test repair +1 / 1")
            self.assertIn("missing expected failures 1", out)
            self.assertIn("coverage review", out)
            self.assertIn("Check floats.", trial.invoke("diff"))
            self.assertEqual(state["model_calls"], len(trial.observed))
            self.assertEqual([r["repair_counter"] for r in task["feedback"] if "repair_counter" in r],
                             ["baseline_repairs", "test_repairs", "test_repairs", "repairs"])
        self.assertEqual([e["path"] for e in task["frozen_tests"]["edits"]], state["policy"]["test_paths"][:4])
        proof, = task["frozen_tests"]["repair_proofs"]
        self.assertNotEqual(proof["unfixed_head"], task["head"])
        self.assertTrue(task["candidate_evidence"]["passed"])
        self.assertNotIn("merge_sha", task)
        if not blocked:
            trial.invoke("approve", answer="approve")
            done = supervise(root, max_ticks=10, wait=waits.append)
            self.assertEqual(done["status"], "COMPLETED")
            self.assertIn("Verified local merge", trial.invoke("status"))
            self.assertIn("Created local branch", trial.invoke("export", "autonomous/result"))
            self.assertEqual(trial.state()["model_calls"], state["model_calls"])
