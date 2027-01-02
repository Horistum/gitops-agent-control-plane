"""The tester can repair an invalid draft and a later base mismatch without two rewrites."""
import ast
from copy import deepcopy
import unittest
from unittest.mock import patch

from agent_runtime import project_checks, project_test_correction as correction
from agent_runtime.context import role_view
from agent_runtime.controller import Controller
from agent_runtime.io import Closed, canonical
from agent_runtime.reasoning import provider_request
from agent_runtime.store import Store
import test_project_evidence as fixtures


class Preflight(unittest.TestCase):
    def setUp(self):
        self.policy = dict(project_workflow=dict(autonomous_repair="v1", evidence_review="v1",
                                                 coordinated_review="v1"),
                           limits=dict(context_bytes=100000, edit_bytes=100000, repairs=2),
                           test_paths=["tests/test_one.py"])
        self.task = dict(id="TASK-1", attempt=1, phase="tester", head="a", base="b", spec_hash="c",
                         working_set=["app.py"], feedback=[])
        self.edit = dict(path="tests/test_one.py", delete=False, expected_sha256="", content="draft")
        self.raw = dict(edits=[self.edit], bindings=[], probes=[])

    def test_run_test_is_a_fallback_only_for_plain_cases_without_test_methods(self):
        src = "import unittest\nclass Case(unittest.TestCase):\n    def runTest(self): pass\n"
        fallback = dict(test_id="test_one.Case:runTest")
        normal = dict(test_id="test_one.Case:test_normal")
        project_checks._check_methods(ast.parse(src), "test_one.", [fallback])
        both = ast.parse(src + "    def test_normal(self): pass\n")
        project_checks._check_methods(both, "test_one.", [normal])
        with self.assertRaises(Closed):
            project_checks._check_methods(both, "test_one.", [normal, fallback])
        with self.assertRaises(Closed):
            project_checks._check_methods(ast.parse(src), "test_one.", [])

    def test_detect_mistyped_or_shadowed_methods_before_applying_a_draft(self):
        source = "import unittest\nclass Case(unittest.TestCase):\n    def test_one(self): pass\n"
        bound = dict(test_id="test_one.Case:test_one")
        absent = dict(test_id="test_one.Case:test_absent")
        for text, bindings in [(source, [absent]), (source, [bound, absent]),
                               (source.replace("import unittest", "from unittest import TestCase as TC")
                                      .replace("unittest.TestCase", "TC"), [absent]),
                               (source.replace("import unittest", "import unittest as ut")
                                      .replace("unittest.TestCase", "ut.TestCase"), [bound, absent]),
                               (source, [dict(test_id="test_one.Case.test_one")]),
                               (source + "    def test_one(self): pass\n", [bound])]:
            with self.subTest(bindings=bindings), self.assertRaises(Closed):
                project_checks._check_methods(ast.parse(text), "test_one.", bindings)
        for text in (source + "def load_tests(*args): pass\n",
                     source + "Case.test_absent = Case.test_one\n",
                     source.replace("import unittest", "from elsewhere import unittest"),
                     source.replace("import unittest", "import unittest\nunittest = dynamic"),
                     source.replace("unittest.TestCase", "Parent"),
                     source.replace("    def test_one", "    @decorator\n    def test_one")):
            project_checks._check_methods(ast.parse(text), "test_one.", [bound, absent])

    def test_no_draft_for_an_unauthorized_path_size_supplement_or_legacy_rejection(self):
        def remember():
            correction.remember(self.policy, self.task, self.raw, preflight=True)
            self.assertNotIn("test_correction", self.task)
        for edits in [[], [self.edit, self.edit], [dict(self.edit, path="app.py")],
                      [dict(self.edit, delete=True)], [dict(self.edit, expected_sha256="wrong")],
                      [dict(self.edit, content="é" * 33000)]]:
            with patch.dict(self.raw, edits=edits):
                remember()
        for change in (dict(supplement={"cases": []}), dict(frozen_tests={}),
                       dict(baseline_repairs=1, test_repairs=2)):
            with patch.dict(self.task, change):
                remember()
        with patch.dict(self.policy["project_workflow"], coordinated_review=None):
            remember()
        with patch.dict(self.policy["limits"], edit_bytes=2):
            remember()

    def test_rejection_bound_to_revision_attempt_exact_draft_and_feedback(self):
        correction.remember(self.policy, self.task, self.raw, preflight=True)
        self.task.update(baseline_repairs=1)
        rejection = dict(phase="tester", kind="test_binding", repair_counter="baseline_repairs",
                         repair_target="tester", detail="Invalid helper")
        self.task["feedback"].extend([rejection] + [dict(phase="tester", kind="protocol")] * 4)
        self.assertIn("Invalid helper", str(role_view(self.task, "tester")))
        for phase in ("tester", "architect", "reviewer", "developer", "chief_plan"):
            self.assertNotIn("draft", str(role_view(self.task, phase)))
        response = dict(bindings=[], probes=[], corrections=[dict(original="draft", replacement="fixed")])
        def apply():
            return correction.apply(self.policy, self.task, response)
        self.assertEqual(apply()["edits"][0]["content"], "fixed")
        saved = self.task["test_correction"]
        for target, change in [(self.task, dict(head="different")), (self.task, dict(attempt=2)),
                               (self.task, dict(supplement={"cases": []})), (self.task, dict(frozen_tests={})),
                               (rejection, dict(kind="baseline_mismatch")), (rejection, dict(repair_target="developer")),
                               (saved, dict(feedback_index=1)), (saved["draft"], dict(source="other draft")),
                               (response, dict(corrections=[])), (response, dict(edits=[self.edit]))]:
            with self.subTest(change=change), patch.dict(target, change), self.assertRaises(Closed):
                apply()

    def test_two_rejections_correct_in_place_and_recheck_the_exact_assembled_suite(self):
        fixture = fixtures.IsolatedChecks()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        case = fixture.trial.case
        # The old tester sent unrelated examples on both rewrites. A source
        # larger than the old draft cutoff is realistic for a CLI matrix.
        with (case.product / "tests/test_base.py").open("a") as out:
            out.write("# pre-existing fixture example\n" * 500)
        case.git("commit", "-qam", "Expanded tests")
        project = fixture.trial.project
        _, head, policy, goal, _ = project.inputs("Return two by default. Reject reserved 33 and 34.")
        policy["project_workflow"]["coordinated_review"] = "v1"
        engine = project.start(policy, goal, head)
        turns = []
        def answer(payload):
            response = fixture.answer(payload)
            if payload["phase"] != "tester":
                return response
            result = response["result"]
            if not turns:
                result["bindings"][0]["test_id"] += "_typo"
                result["edits"][0]["content"] += "# first independent fixture\n" * 1250
            else:
                result.pop("edits")
                result["corrections"] = []
            if len(turns) < 2:
                result["probes"][0]["base_failures"] = []
            turns.append((deepcopy(payload), deepcopy(result)))
            return response

        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=answer):
            for _ in range(20):
                state = engine.tick()
                self.assertEqual(state["status"], "RUNNING", state.get("reason"))
                if engine.task.get("baseline_repairs"):
                    break
            self.assertEqual(engine.task["phase"], "tester")
            self.assertNotIn("proposed_tests", engine.task)
            self.assertIsNone(engine.task["frozen_tests"])
            self.assertEqual(engine.task["feedback"][-1]["kind"], "test_binding")
            self.assertEqual(len(turns), 1)
            production = engine.task["head"]
            self.assertIsNone(engine.repo.read(production, policy["test_paths"][0]))
            engine.store.after_receipt = lambda _: self._crash()
            with self.assertRaises(KeyboardInterrupt):
                engine.tick()
            self.assertEqual(Store(engine.root).state["pending"]["kind"], "model")
            engine = Controller(engine.root)
            self.assertEqual(engine.tick()["phase"], "apply_tester")
            self.assertEqual(len(turns), 2)
            self.assertEqual(engine.tick()["phase"], "independent_baseline")
            self.assertEqual(engine.tick()["phase"], "tester")
            self.assertEqual(engine.task["head"], production)
            reason = engine.task["feedback"][-1]
            self.assertEqual(reason["test_mismatch"]["unexpected_failures"]["total"], 1)
            self.assertEqual(reason["repair_counter"], "test_repairs")
            self.assertIsNone(engine.task["frozen_tests"])
            self.assertEqual(engine.tick()["phase"], "apply_tester")
            self.assertEqual(engine.tick()["phase"], "independent_baseline")
            self.assertEqual(engine.tick()["phase"], "independent_verify")
            self.assertEqual(engine.tick()["phase"], "independent_verify")
            self.assertEqual(engine.tick()["phase"], "reviewer")
            self.assertNotIn("test_correction", engine.task)
        self.assertEqual(len(turns), 3)
        initial, first, second = turns
        self.assertIn("tests/test_base.py", initial[0]["sources"])
        self.assertTrue(first[0]["retrieval"]["test_correction"]["preflight"])
        self.assertIn("No execution yet", provider_request(first[0])["instructions"])
        self.assertNotIn("preflight", second[0]["retrieval"]["test_correction"])
        self.assertEqual(second[0]["retrieval"]["test_correction"]["bindings"], first[1]["bindings"])
        self.assertIn("test_mismatch", provider_request(second[0])["instructions"])
        source = initial[1]["edits"][0]["content"]
        for payload, response in (first, second):
            wire = provider_request(payload)
            self.assertIn("corrections", wire["output_schema"]["required"])
            self.assertNotIn("edits", wire["output_schema"]["properties"])
            self.assertEqual(payload["retrieval"]["test_correction"]["source"], source)
            self.assertNotIn("tests/test_base.py", payload["sources"])
            self.assertIn("app.py", payload["sources"])
            self.assertLess(len(canonical(response)), len(canonical(initial[1])) // 10)
            self.assertLess(len(canonical([wire, response])), len(canonical([provider_request(initial[0]), initial[1]])))
        task = engine.task
        self.assertEqual((task["baseline_repairs"], task["test_repairs"], task["repairs"]), (1, 1, 0))
        self.assertTrue(task["frozen_tests"]["edits"][0]["content"].startswith(source))
        self.assertTrue(task["candidate_evidence"]["passed"])
        self.assertNotIn("merge_sha", task)
        self.assertEqual(engine.state["model_calls"], len(fixture.trial.observed))

    @staticmethod
    def _crash():
        raise KeyboardInterrupt


if __name__ == "__main__":
    unittest.main()
