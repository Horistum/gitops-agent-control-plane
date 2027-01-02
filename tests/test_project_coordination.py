"""Public CLI and supervised repair, with a deterministic Codex peer and disposable Git products."""
from copy import deepcopy
import os
import sys
import unittest
from unittest.mock import patch

from agent_runtime import project_coordination as coordination, project_repairs
from agent_runtime.io import Closed, atomic_json, read_json
from agent_runtime.supervisor import supervise
import test_project_checks as fixtures
from test_project_cli import IMAGE


class Coordinated(unittest.TestCase):
    def setUp(self):
        trial = self.trial = fixtures.ProjectChecks()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        case = trial.case
        home = case.root / "private"
        home.mkdir(mode=0o700)
        (home / "codex").symlink_to(sys.executable)
        self.enterContext(patch.dict(os.environ, PATH=str(home) + os.pathsep + os.environ["PATH"]))
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.preflight"))
        case.setup = ["init", "--allow", "app.py", "--image", IMAGE, "--codex-home", str(home),
                      "--model-calls", "20"]
        trial.records(review_gap=True)
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.answer))
        self.issues, self.reviews, self.extensions = [], [], []
        self.gaps = {("architect_accept", 1): "Check floats."}
        self.args = ("run", "Return two by default. Accept only integer counts.", "--coordinate")

    def answer(self, payload):
        phase = payload["phase"]
        if phase == "chief_plan":
            referral = payload["retrieval"]["architect_consultation"]
            self.assertEqual(referral["routes"], {"test": "tester"})
            self.issues.append(referral["issue"])
            return dict(result=dict(verdict="test", summary="Cover all disputed inputs independently.",
                                    requested_files=[], risk="low"), usage=dict(input_tokens=200, output_tokens=30))
        response = self.trial.reply(payload)
        result = response["result"]
        index = self.trial.observed.count(phase)
        if phase == "developer":
            edit, = result["replacements"]
            edit["content"] = edit["content"].replace("isinstance(n, int)", "type(n) is int")
            if index == 2:
                self.assertIn("above 255", payload["retrieval"]["change_review"]["untrusted_draft"]["correction"])
                edit["content"] = edit["content"].replace("n >= 0", "0 <= n <= 255")
        if phase == "tester":
            check = payload["retrieval"]["independent_checks"]
            edit, = result["edits"]
            if "supplement" not in check:
                header = "def check_malformed(case, variant):\n"
                edit["content"] = edit["content"].replace(header, header + (
                    "    invalid = {'nested': [3], 'ownership': {}, 'discriminator': None,\n"
                    "               'printable': 'three', 'unresolved': []}\n"
                    "    if variant in invalid:\n"
                    "        case.control(value({'n': 3}), 3)\n"
                    "        case.assertIsNone(value({'n': invalid[variant]}))\n"
                    "        return\n"))
            else:
                cases = check.get("cases", [])
                self.extensions.append(cases)
                edge, other = {2: ("True", "2.5"), 3: ("[]", "{}"), 4: ("256" if len(cases) == 3 else "''", "None")}[index]
                edit["content"] = (
                    "from app import value\n"
                    "def check_revision(case, variant):\n"
                    "    case.control(value({'n': 255}), 255)\n"
                    f"    n = {edge} if variant == 'revision' else {other}\n"
                    "    case.assertIsNone(value({'n': n}))\n")
                if cases:
                    result["coverage_links"] = [dict(id=c["id"], test="AC-1/"+v)
                                                for c, v in zip(cases, ("revision", "neighbor"))]
                    if len(cases) == 3:
                        edit["content"] += (
                            "import unittest\n"
                            "class MoreCases(unittest.TestCase):\n"
                            "    def test_string(self):\n"
                            "        self.assertEqual(value({'n': 4}), 4)\n"
                            "        self.assertIsNone(value({'n': '4'}))\n")
                        name = edit["path"].split("/")[-1][:-3] + ".MoreCases:test_string"
                        result["bindings"].append(dict(criterion_id="AC-1", test_id=name, mode="new_behavior"))
                        result["coverage_links"].append(dict(id=cases[-1]["id"], test=name))
        if phase in ("reviewer", "architect_accept"):
            self.reviews.append((phase, payload["task"]["head"]))
            if phase == "architect_accept" and index == 1 and self.reviews[0][1] == self.reviews[-1][1]:
                self.assertNotIn("Check boolean values.", str(payload))
            gap = self.gaps.get((phase, index))
            if gap:
                result.update(verdict="fix", findings=[dict(kind="testing", severity="medium", description=gap)])
                if gap == "Check None.":
                    result["findings"].append(dict(kind="testing", severity="medium", description="Check strings."))
                result["acceptance_evidence"][0]["status"] = "gap"
        return response

    def drive(self):
        with patch("agent_runtime.project_cli.start_background", return_value=123) as launch:
            self.trial.invoke(*self.args, "--background", answer="run")
        root, = launch.call_args.args
        supervise(root, max_ticks=90, wait=lambda _: None)
        state = self.trial.state()
        self.assertEqual(state["status"], "NEEDS_DECISION", self.trial.invoke("status"))
        self.assertEqual(state["task"]["resume_phase"], "merge")
        return state

    def test_recover_rebuilds_three_frozen_modules_and_proves_defect_on_the_old_tree(self):
        self.gaps = {("reviewer", 2): "Check lists.", ("architect_accept", 1): "Check None."}
        trial = self.trial
        trial.invoke("run", "Return two by default. Accept only integer counts from 0 to 255.",
                     answer="run", expected=2)
        old = trial.state()
        self.assertIn("exhausted", old["reason"])
        self.assertEqual(len(old["task"]["frozen_tests"]["edits"]), 3)
        args = ("recover", old["run_id"], "--correct", "Reject counts above 255")
        before = list(trial.observed)
        with patch("agent_runtime.controller.runtime_fingerprint", return_value="1"*64):
            preview = trial.invoke(*args, "--dry-run")
            trial.invoke("cancel", answer="cancel", expected=2)
        self.assertIn("3 test modules", preview)
        self.assertEqual(trial.state(), old)
        self.assertIn("cancelled", trial.invoke(*args, expected=2))
        self.assertEqual(before, trial.observed)
        trial.invoke("cancel", answer="cancel")
        prior = trial.project.root() / "state.json"
        saved = read_json(prior)
        bad = deepcopy(trial.state())
        bad["archive"][-1]["frozen_tests"]["edits"][0]["content"] += "# altered"
        atomic_json(prior, bad)
        self.assertIn("prefix", trial.invoke(*args, "--dry-run", expected=2))
        atomic_json(prior, saved)
        bad = deepcopy(trial.state())
        task = bad["archive"][-1]
        task["frozen_tests"]["guard_repairs"] = [{"receipt": "d" * 64}]
        atomic_json(prior, bad)
        self.assertIn("nontransferable", trial.invoke(*args, "--dry-run", expected=2))
        del task["frozen_tests"]["guard_repairs"]
        task["role_results"][task["resume_phase"]]["summary"] = "changed"
        atomic_json(prior, bad)
        self.assertIn("differs from its receipt", trial.invoke(*args, "--dry-run", expected=2))
        atomic_json(prior, saved)
        self.assertIn("No action", trial.invoke(*args))
        self.assertEqual(before, trial.observed)
        self.gaps.clear()
        trial.invoke(*args, "--review-code", "--one", answer="run", expected=2)
        self.assertIn("Original tests passed.", trial.invoke("resume", expected=2))
        self.assertEqual(trial.state()["task"]["phase"], "tester")
        out = trial.invoke("resume", expected=2)
        self.assertIn("NEEDS_DECISION", out)
        state = trial.state()
        self.assertEqual(read_json(prior), saved)
        self.assertNotEqual(state["run_id"], old["run_id"])
        self.assertEqual(state["model_calls"], len(trial.observed) - len(before))
        self.assertEqual(trial.observed[len(before):], [
            "discovery", "architect", "architect", "test_design", "developer", "tester", "reviewer", "architect_accept"])
        frozen = state["task"]["frozen_tests"]
        self.assertEqual(frozen["edits"][:-1], old["task"]["frozen_tests"]["edits"])
        self.assertEqual(len(frozen["case_bindings"]), 3)
        self.assertTrue(frozen["repair_proofs"][0]["failed"][0].endswith("_revision"))
        self.assertNotIn("approval", state["task"])
        self.assertEqual(self.trial.case.git("status", "--porcelain"), "")

    def test_blind_opinions_share_one_repair_and_do_not_approve(self):
        state = self.drive()
        task = state["task"]
        self.assertEqual((task["repairs"], task["test_repairs"]), (0, 1))
        self.assertEqual(self.trial.observed.count("tester"), 2)
        self.assertEqual(len(self.issues), 1)
        self.assertEqual([c["role"] for c in self.extensions[0]], ["reviewer", "architect_accept"])
        self.assertEqual(len(task["frozen_tests"]["case_bindings"]), 2)
        self.assertEqual([r for r, _ in self.reviews], ["reviewer", "architect_accept"]*2)
        before, same, after, final = [head for _, head in self.reviews]
        self.assertEqual(before, same)
        self.assertEqual(after, final)
        self.assertNotEqual(before, after)
        self.assertNotIn("coverage_review", task)

    def test_no_spare_advisory_capacity_keeps_review_blocking(self):
        self.gaps.clear()
        with patch.object(coordination, "_affordable", return_value=False):
            state = self.drive()
        self.assertEqual([r for r, _ in self.reviews], ["reviewer", "reviewer", "architect_accept"])
        self.assertEqual(state["task"]["test_repairs"], 1)

    def test_third_proof_only_gap_needs_chief_and_spends_one_unused_production_slot(self):
        self.gaps = {("reviewer", 2): "Check lists.", ("architect_accept", 3): "Check empty strings."}
        state = self.drive()
        task = state["task"]
        self.assertEqual((task["repairs"], task["test_repairs"]), (0, 3))
        self.assertTrue(task["proof_reserve_used"])
        self.assertIn("proof_exchange", self.issues[-1])
        self.assertFalse(project_repairs.may_exchange(state["policy"], task))
        self.assertEqual(project_repairs.remaining(state["policy"], task, "developer"), 1)
        self.assertEqual(len(task["frozen_tests"]["edits"]), 4)
        self.assertEqual(self.trial.observed.count("developer"), 1)
        self.assertLessEqual(state["model_calls"], 20)


class CaseBinding(unittest.TestCase):
    def test_combined_advice_cannot_downgrade_a_production_fix_or_move_between_heads(self):
        from control_plane_core import fingerprint
        from agent_runtime.context import role_view
        from agent_runtime.project_revision import _require_revision
        original = dict(summary="Check input", findings=[dict(kind="testing", severity="medium",
                        description="Check boolean values.")], acceptance_evidence=[], verdict="fix")
        task = dict(head="a", base="b", attempt=1, spec_hash="c", frozen_tests={},
                    role_results={}, feedback=[dict(phase="architect_accept", kind="coverage",
                                                    summary="private prior reviewer")])
        checkpoint = dict(head="a", base="b", attempt=1, spec_hash="c", frozen_hash=fingerprint({}))
        task.update(review_checkpoint=checkpoint, coverage_review=dict(checkpoint=checkpoint, review=original,
                    binding=fingerprint([checkpoint, original])))
        self.assertNotIn("private prior reviewer", str(role_view(task, "architect_accept")))
        with self.assertRaisesRegex(Closed, "independent review"):
            _require_revision(dict(task=task, policy={}), None)
        fix = dict(summary="Reject foreign data.", verdict="fix", findings=[], acceptance_evidence=[])
        with self.assertRaisesRegex(Closed, "changed"):
            coordination.combine(dict(task, head="foreign"), "architect_accept", fix)
        result = coordination.combine(task, "architect_accept", fix)
        self.assertEqual([f["kind"] for f in result["findings"]], ["testing", "correctness"])
        self.assertNotIn("coverage_review", task)

    def test_only_the_production_criterion_requires_failure_on_the_unfixed_head(self):
        def case(role, kind, key):
            return role, dict(findings=[dict(kind=kind, severity="medium", description=kind)],
                              acceptance_evidence=[dict(status="gap", criterion_id=key, evidence=key)])
        cases = coordination._cases([case("reviewer", "testing", "AC-2"),
                                     case("architect_accept", "correctness", "AC-1")])
        extra = dict(unfixed_head="a", criteria=["AC-1", "AC-2"])
        coordination.attach(extra, cases)
        self.assertEqual(extra["reproduce_criteria"], ["AC-1"])
        self.assertEqual(extra["cases"][1]["required_test"], "AC-1/revision")
        self.assertEqual(extra["cases"][0]["criteria"], ["AC-2"])

    def test_production_case_needs_a_red_revision_and_each_criterion_has_evidence(self):
        review = dict(summary="Both required", findings=[dict(kind="security", severity="medium",
                      description="Reject malformed fields.")], acceptance_evidence=[
                          dict(status="gap", criterion_id=k, evidence=k) for k in ("AC-1", "AC-2")])
        cases = coordination.obligations(review, "reviewer")
        self.assertEqual([c["criteria"] for c in cases[1:]], [["AC-1"], ["AC-2"]])
        supplement = dict(unfixed_head="a", criteria=["AC-1"])
        coordination.attach(supplement, cases[:1])
        bindings = [dict(test_id="method", criterion_id="AC-1")]
        with self.assertRaisesRegex(Closed, "paired revision"):
            coordination.link_cases(dict(supplement=supplement), dict(coverage_links=[dict(id="Q1", test="method")]),
                                    [], bindings)

    def test_distinct_issues_cannot_claim_one_method_or_reuse_an_old_method(self):
        task = {"supplement": {"cases": [dict(id=k, criteria=["AC-1"]) for k in ("Q1", "Q2")]}}
        bindings = [dict(test_id="a", criterion_id="AC-1"), dict(test_id="b", criterion_id="AC-2")]
        for values in (["a"], ["a", "a"], ["a", "b"], ["a", "old"]):
            with self.subTest(values=values), self.assertRaises(Closed):
                links = [dict(id=f"Q{i}", test=t) for i, t in enumerate(values, 1)]
                coordination.link_cases(task, {"coverage_links": links}, [], bindings)
